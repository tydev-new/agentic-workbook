"""Flagged AgentCore path: propose, look up, check, then decide.

The shape of the request gate, the fixed sales read, and the rule that a
non-positive baseline is not a lift percent come from the answerability
pilot. This module adds the report spec, the bounded read-only tool loop,
reconciliation, freshness, roles, and margin.

Numbers are computed here. An explanation from the model is attached only
when it repeats the figure this module already published.
"""

from __future__ import annotations

import logging
import math
import os
import re
from datetime import date, timedelta

from agent.catalog import AS_OF_UTC, PROMOS_BY_ID, SKUS_BY_ID
from agent.interpret import detect_metric, normalize, one_metric, split_metric_field
from agent.metrics import baseline_dates, eligible_stores, iter_daily_facts
from agent.report_catalog import bind_report, exact_promos, load_report, mentioned_promos, without_negations
from agent.sheets import (
    _chart,
    _emit_trace,
    _package,
    _percent,
    _remember,
    _sourced,
    _write,
    glue_table,
    initial_state,
    provenance,
)

logger = logging.getLogger(__name__)

CONTACT = re.compile(r"\b(?:shoppers?|customers?) (?:e-?mails?|addresses?|phone numbers?)\b|\b(?:e-?mails?)\b")
EXPOSURE = re.compile(r"\b(?:saw|viewed|impressions?|exposure|reach)\b")
SLICE = re.compile(r"\bby region\b|\bper region\b|\beach region\b|\bby sku\b|\btop\b.+\bskus?\b")
LAST_YEAR = re.compile(r"\blast year\b")
PERCENT = re.compile(r"\d+(?:\.\d+)?\s*percent")


class SourceUnavailable(Exception):
    """The sales source could not be read. The original error is not kept."""


def can_apply(payload) -> bool:
    """Same rule as the Excel and Sheets add-ins.

    A legacy shell payload has no decision and may be applied. A flagged
    payload applies only when the decision is ANSWER and there is a write plan.
    """
    if not isinstance(payload, dict):
        return False
    writes = payload.get("writes")
    if not isinstance(writes, list) or not writes:
        return False
    if "decision" in payload and payload["decision"] != "ANSWER":
        return False
    return True


def log_decision(prompt: str, result: dict) -> None:
    del prompt
    logger.info("agent loop: %s/%s", result.get("decision"), result.get("reason"))
    if result.get("decision") == "ANSWER":
        _emit_trace(result.get("intent") or "", "", result.get("handbook_rules") or [])


def evidence_sql(promo) -> str:
    """Fixed read for the approved promotion. The question text is not interpolated."""
    windows = _windows(promo)

    def dates(values):
        return ", ".join(f"DATE '{value.isoformat()}'" for value in values)

    columns = []
    for name, values in windows.items():
        in_window = f"sale_date IN ({dates(values)})"
        columns.extend(
            (
                f"COUNT(CASE WHEN {in_window} THEN 1 END) AS {name}_rows",
                f"COUNT(DISTINCT CASE WHEN {in_window} AND net_sales IS NOT NULL THEN sale_date END) AS {name}_days",
                f"SUM(CASE WHEN {in_window} THEN net_sales END) AS {name}_sales",
                f"SUM(CASE WHEN {in_window} THEN units END) AS {name}_units",
            )
        )
    stores = ", ".join(f"'{store.store_id}'" for store in eligible_stores(promo.end))
    all_days = [day for values in windows.values() for day in values]
    return (
        f"SELECT store_id, {', '.join(columns)} FROM {glue_table('daily_sales')} "
        f"WHERE sku_id = '{promo.sku_id}' AND store_id IN ({stores}) "
        f"AND sale_date IN ({dates(all_days)}) GROUP BY store_id ORDER BY store_id"
    )


def local_rows(promo) -> list[dict]:
    """Per-store promo and baseline coverage from the synthetic facts."""
    windows = _windows(promo)
    by_day = {day: name for name, days in windows.items() for day in days}
    store_ids = {store.store_id for store in eligible_stores(promo.end)}
    groups: dict[tuple, list] = {}
    for fact in iter_daily_facts():
        window = by_day.get(fact["sale_date"])
        if window is None or fact["store_id"] not in store_ids or fact["sku_id"] != promo.sku_id:
            continue
        groups.setdefault((fact["store_id"], window), []).append(fact)
    rows = []
    for store_id in sorted(store_ids):
        item = {"store_id": store_id}
        for window in ("promo", "baseline"):
            facts = groups.get((store_id, window), [])
            item[f"{window}_rows"] = len(facts)
            item[f"{window}_days"] = len({fact["sale_date"] for fact in facts})
            item[f"{window}_sales"] = round(sum(fact["net_sales"] for fact in facts), 2)
            item[f"{window}_units"] = round(sum(fact["units"] for fact in facts), 2)
        rows.append(item)
    return rows


def run_agent_loop(prompt: str, body: dict | None, interpreter, world: dict | None = None) -> dict:
    from agent.jev_router import jev_enabled, oos_stop_threshold, out_of_scope_stop, should_stop_out_of_scope
    from agent.model_router import BudgetExceeded, budget_outcome
    from agent.trace import RunTrace, attach_trace

    trace = RunTrace()
    if interpreter is not None and hasattr(interpreter, "begin_request"):
        interpreter.begin_request(trace)
    try:
        result = _run_agent_loop(prompt, body, interpreter, world, trace)
    except BudgetExceeded as exc:
        result = budget_outcome(exc.cap)
    if (
        jev_enabled()
        and isinstance(result, dict)
        and result.get("decision") == "ANSWER"
        and should_stop_out_of_scope(getattr(trace, "jev", None), oos_stop_threshold())
    ):
        result = out_of_scope_stop()
    return attach_trace(result, trace)


def _run_agent_loop(prompt: str, body: dict | None, interpreter, world: dict | None, trace) -> dict:
    from agent.jev_router import decide_path, jev_enabled, oos_stop_threshold, out_of_scope_stop, should_stop_out_of_scope
    from agent.path_router import CodeInterpreter, SingleModelInterpreter, code_proposal

    spec = load_report()
    body = body or {}
    world = world or {}
    history = list(body.get("history") or [])
    role, refusal = _require_role(body, spec)
    if refusal is not None:
        trace.path = "plain_code"
        trace.model_id = "none"
        return refusal
    text = normalize(prompt)
    cap = int(spec["lookup_cap"])
    trace.start("routing")
    decision, jev_result = decide_path(prompt, history)
    trace.stop("routing")
    trace.path = decision.path
    if jev_result is not None:
        trace.record_jev(jev_result)
    if decision.path == "plain_code":
        interpreter = CodeInterpreter(code_proposal(decision))
        trace.model_id = "none"
    elif decision.path == "single_model":
        interpreter = SingleModelInterpreter(interpreter)
        if getattr(interpreter.inner, "current_model", None):
            trace.model_id = interpreter.inner.current_model
        elif interpreter.inner is None:
            trace.model_id = "none"
    else:
        if getattr(interpreter, "current_model", None):
            trace.model_id = interpreter.current_model
        elif interpreter is None:
            trace.model_id = "none"
    if getattr(interpreter, "trace", None) is None and hasattr(interpreter, "trace"):
        interpreter.trace = trace
    inner = getattr(interpreter, "inner", interpreter)
    if getattr(inner, "trace", None) is None and hasattr(inner, "trace"):
        inner.trace = trace

    if not text or len(prompt) > 500:
        return _ask(
            "ambiguous",
            "Ask for Blueberry Bash sales lift or Blueberry Bash gross margin.",
            None,
            "Blueberry Bash sales lift",
        )
    from agent.composite import maybe_composite
    from agent.exploratory import consider_store

    store = consider_store(prompt, text, role, spec)
    if store is not None:
        return store
    trace.start("planning")
    composite = maybe_composite(prompt, text, role, spec, interpreter, world, body, trace)
    trace.stop("planning")
    if composite is not None:
        trace.start("policy_check")
        trace.stop("policy_check")
        return composite
    if CONTACT.search(text):
        return _denied(
            "denied",
            "Shopper email is not answered. This request is denied. Shopper contact data is not available.",
            "shopper_email",
            "Shopper email",
        )
    if EXPOSURE.search(text):
        named_here = exact_promos(text)
        label = f"{named_here[0].name} shopper exposure" if len(named_here) == 1 else "Shopper exposure"
        return _stop(
            "missing_data",
            f"{label} is not answered. Exposure data is missing. No estimate is used.",
            "shopper_exposure",
            label,
            evidence=[{"input": "shopper_exposure", "status": "missing", "detail": "No exposure data is on the approved report."}],
        )

    trace.start("planning")
    proposal = _propose(interpreter, prompt, history)
    trace.stop("planning")
    if proposal.get("unparsed"):
        return _stop(
            "source_unavailable",
            "The model response could not be read. No preview was created.",
            None,
            "Blueberry Bash sales lift",
            proposal=_public_proposal(proposal),
        )

    prior = normalize(" ".join(
        str(turn.get("content") or "")
        for turn in history
        if isinstance(turn, dict) and turn.get("role") == "user"
    ))
    named, promo_status, typed = mentioned_promos(text)
    if promo_status == "ambiguous" or (not named and mentioned_promos(prior)[1] == "ambiguous"):
        seen = ", ".join(promo.name for promo in named) or "more than one catalog promotion"
        return _ask(
            "ambiguous_promo",
            "Two promotions are close to that wording. Which catalog promotion should I use for sales lift? Seen: " + seen + ".",
            "sales_lift" if "lift" in text else None,
            "sales lift",
        )
    if not named:
        named, promo_status, typed = mentioned_promos(prior)
    correction = None
    if len(named) == 1:
        spec = bind_report(named[0])
        if typed:
            correction = (typed, named[0].name)
    from agent.path_router import _named_metrics

    stated = detect_metric(text) or detect_metric(prior)
    if trace.path == "single_model":
        proposal = _bind_single_model_report(proposal, spec, named, stated)
    named_metrics = _named_metrics(text) or _named_metrics(prior)
    if len(named_metrics) > 1:
        return _ask(
            "one_metric",
            "The request named more than one metric. Ask again with a single metric. Seen: "
            + ", ".join(sorted(named_metrics))
            + ".",
            "sales_lift" if "sales_lift" in named_metrics else sorted(named_metrics)[0],
            "single metric",
        )
    blob = normalize(text + " " + prior)
    grounded = _names_promo(blob, spec) or correction is not None
    period = _resolve_period(text)
    raw_metric = proposal.get("metric")
    field_metrics = list(proposal.get("metrics") or [])
    if isinstance(raw_metric, str):
        split = split_metric_field(raw_metric)
        if len(split) > 1:
            field_metrics = split
    if len(field_metrics) > 1:
        positive = without_negations(text + " " + prior)
        names_both = ("lift" in positive or "perform" in positive) and "margin" in positive
        if names_both or stated not in field_metrics:
            return _ask(
                "one_metric",
                "The request named more than one metric in one field. Ask again with a single metric. Seen: "
                + ", ".join(field_metrics)
                + ".",
                field_metrics[0],
                field_metrics[0].replace("_", " "),
                proposal=_public_proposal(proposal),
            )
        proposed_metric = stated
    else:
        proposed_metric = one_metric(raw_metric) if isinstance(raw_metric, str) else raw_metric
    if isinstance(proposed_metric, str) and proposed_metric not in spec["metrics"]:
        proposed_metric = None
    proposed_promo = (proposal.get("scope") or {}).get("promo_id")
    public = _public_proposal(proposal)
    metric_id = stated if stated in spec["metrics"] else proposed_metric if proposed_metric in spec["metrics"] else None
    label = spec["metrics"][metric_id]["label"] if metric_id and grounded else _unconfirmed_label(stated, proposed_metric, spec)

    from agent.exploratory import consider_exploratory, log_unsupported

    explored = consider_exploratory(prompt, text, role, spec, stated)
    if explored is not None:
        return explored
    if SLICE.search(text) or LAST_YEAR.search(text):
        assumed = f"{label} was asked for a breakout or period that has no approved report. Recorded as a proposal only. The rulebook was not changed."
        log_unsupported(question=prompt, role=role, spec=spec, metric_key="unsupported:breakout", assumed_definition=assumed)
        return _stop(
            "unsupported_metric",
            f"{label} is not answered. No approved report covers that breakout or period.",
            metric_id,
            label,
            proposal=public,
        )
    if not grounded or metric_id not in spec["metrics"]:
        if metric_id in spec["metrics"] and not _near_miss(text):
            return _ask(
                "ambiguous",
                f"{spec['metrics'][metric_id]['label']} needs a promotion name. The approved report covers Blueberry Bash.",
                metric_id,
                spec["metrics"][metric_id]["label"],
                proposal=public,
            )
        short = _unconfirmed_label(stated, proposed_metric, spec)
        assumed = (
            f"{short} was asked, but no catalog promotion matches the name. "
            "Recorded as a proposal only. The rulebook was not changed."
        )
        log_unsupported(
            question=prompt,
            role=role,
            spec=spec,
            metric_key="unsupported:" + (stated or proposed_metric or "unknown"),
            assumed_definition=assumed,
        )
        return _stop(
            "unsupported_metric",
            f"{short} is not answered. No approved report covers that question, and Blueberry Bash was not substituted.",
            stated if isinstance(stated, str) else None,
            short,
            proposal=public,
        )

    metric = spec["metrics"][metric_id]
    label = metric["label"]
    if role not in spec["allowed_roles"]:
        return _denied(
            "denied",
            f"{label} is not answered. This role cannot run that report.",
            metric_id,
            label,
            proposal=public,
        )
    prior_days = _baseline_days(text)
    window_reply = bool(re.search(r"\b(?:use the )?promo(?:tion)? window\b", text))
    if prior_days is not None and metric_id == "sales_lift" and grounded and spec.get("promo_id"):
        asked_days = prior_days
        length = PROMOS_BY_ID[spec["promo_id"]].length_days
        if asked_days != length:
            return _ask(
                "baseline_window",
                (
                    f"{label} is not answered yet. The approved baseline is the prior {length} days, "
                    f"the same length as the promo. Prior {asked_days} days is a different window. "
                    "Should I use the promo window?"
                ),
                "sales_lift",
                label,
                proposal=public,
            )
        period = {"kind": "promo_window"}
    if window_reply and metric_id in spec["metrics"] and grounded and spec.get("promo_id"):
        period = {"kind": "promo_window"}
    follow_up = window_reply or bool(correction) or (
        prior_days is not None and period.get("kind") == "promo_window" and metric_id == "sales_lift"
    )
    if follow_up and metric_id in spec["metrics"] and spec.get("promo_id"):
        if proposed_metric not in spec["metrics"]:
            proposed_metric = metric_id
        if not proposed_promo:
            proposed_promo = spec["promo_id"]
        proposal = dict(proposal)
        proposal["metric"] = proposed_metric
        scope = dict(proposal.get("scope") or {})
        scope["promo_id"] = proposed_promo
        proposal["scope"] = scope
        proposal["report_id"] = spec["report_id"]
        proposal["period"] = {"kind": "promo_window"}
        public = _public_proposal(proposal)
    if period["kind"] == "ambiguous":
        return _ask(
            "ambiguous",
            (
                f"{label} is not answered yet. Fiscal quarter and calendar quarter are not the same period. "
                "Which one should I use, or should I use the promo window?"
            ),
            metric_id,
            label,
            proposal=public,
        )
    if period["kind"] not in spec["valid_periods"]:
        from agent.exploratory import log_unsupported

        log_unsupported(
            question=prompt,
            role=role,
            spec=spec,
            metric_key="unsupported:period",
            assumed_definition=(
                f"{label} was asked for {period['kind'].replace('_', ' ')}. "
                "The approved period is the promo window. Recorded as a proposal only. The rulebook was not changed."
            ),
        )
        return _stop(
            "unsupported_metric",
            f"{label} is not answered. The approved period is the promo window, not {period['kind'].replace('_', ' ')}.",
            metric_id,
            label,
            proposal=public,
        )
    confirmed = (
        proposal.get("report_id") == spec["report_id"]
        and proposed_promo == spec["promo_id"]
        and proposed_metric == metric_id
    )
    if not confirmed:
        from agent.exploratory import log_unsupported

        log_unsupported(
            question=prompt,
            role=role,
            spec=spec,
            metric_key="unsupported:unconfirmed",
            assumed_definition=(
                f"{label} was proposed, but the proposal did not match the approved report. "
                "Recorded as a proposal only. The rulebook was not changed."
            ),
        )
        return _stop(
            "unsupported_metric",
            f"{label} is not answered. The proposal did not match this report, and Blueberry Bash was not substituted.",
            metric_id,
            label,
            proposal=public,
        )

    bundle = _Bundle(world, PROMOS_BY_ID[spec["promo_id"]])
    trace.start("lookups")
    evidence, used, refused = _gather(interpreter, proposal, spec, bundle)
    trace.stop("lookups")
    loop = {"lookups": len(used), "cap": cap, "tools": used, "refused": refused}
    trace.start("policy_check")
    result = _decide(spec, metric_id, metric, label, evidence, loop, public, prompt, body, bundle)
    trace.stop("policy_check")
    if correction and result.get("message"):
        shown = _original_span(prompt, correction[0])
        result["message"] = f"Corrected {shown} to {correction[1]}. " + result["message"]
        result["highlights"] = [result["message"]]
    return _with_explanation(result, interpreter)


def _gather(interpreter, proposal, spec, bundle):
    allowed = set(spec["tools"])
    cap = int(spec["lookup_cap"])
    evidence = []
    used = []
    refused = []
    if interpreter is None:
        return evidence, used, refused
    while len(used) < cap:
        try:
            name = interpreter.next_tool(proposal, used)
        except Exception as exc:
            if exc.__class__.__name__ == "BudgetExceeded":
                raise
            logger.warning("agent loop: tool plan unavailable")
            break
        if not name or name == "done":
            break
        used.append(name)
        if name not in allowed:
            refused.append(name)
            evidence.append({"tool": name, "status": "refused", "reason": "tool_not_allowed"})
            continue
        evidence.append(_TOOLS[name](bundle))
    return evidence, used, refused


def _decide(spec, metric_id, metric, label, evidence, loop, proposal, prompt, body, bundle=None):
    by_tool = {}
    for item in evidence:
        if item.get("status") != "refused":
            by_tool[item.get("tool")] = item
    promo_ev = by_tool.get("promo_sales")
    if promo_ev is None:
        return _finish_stop("missing_data", f"{label} is not answered. Promo sales were not looked up. No estimate is used.", metric_id, label, evidence, loop, proposal)
    if promo_ev.get("status") == "unavailable":
        return _finish_stop("source_unavailable", f"{label} is not answered. The promo sales source is unavailable. No estimate is used.", metric_id, label, evidence, loop, proposal)
    if promo_ev.get("status") != "present":
        return _finish_stop("missing_data", f"{label} is not answered. Promo sales are missing. No estimate is used.", metric_id, label, evidence, loop, proposal)
    if not _fresh(promo_ev.get("as_of_utc") or "", spec):
        promo_ev["status"] = "stale"
        return _finish_stop(
            "source_unavailable",
            f"{label} is not answered. The promo sales source is older than the freshness window. No estimate is used.",
            metric_id,
            label,
            evidence,
            loop,
            proposal,
        )
    gap = _reconcile(promo_ev, float(spec["reconciliation_tolerance"]))
    if gap is not None:
        daily, ledger, difference = gap
        promo_ev["status"] = "conflict"
        promo_ev["difference"] = difference
        return _finish_stop(
            "reconciliation_failed",
            (
                f"{label} is not answered. Promo sales do not reconcile. "
                f"daily_sales is {_dollars(daily)} and promo_ledger is {_dollars(ledger)}. "
                f"The difference is {_dollars(difference)}, which is outside the tolerance."
            ),
            metric_id,
            label,
            evidence,
            loop,
            proposal,
        )

    if metric_id == "sales_lift":
        base = by_tool.get("baseline_coverage")
        refused_tools = (loop or {}).get("refused") or []
        if base is None and bundle is not None and "baseline_coverage" not in refused_tools:
            # The model left the baseline lookup out of its tool list. Code runs the
            # read only lookup itself, so a missing baseline is reported only after a check.
            base = _tool_baseline(bundle)
            evidence.append(base)
            if isinstance(loop, dict):
                loop["baseline_lookup_by_code"] = True
        if base is None or base.get("status") == "missing":
            return _finish_stop(
                "missing_data",
                f"{label} is not answered. Baseline sales are missing. Missing is not treated as zero, and no lift is calculated.",
                metric_id,
                label,
                evidence,
                loop,
                proposal,
            )
        if base.get("status") == "unavailable":
            return _finish_stop("source_unavailable", f"{label} is not answered. The baseline source is unavailable. No estimate is used.", metric_id, label, evidence, loop, proposal)
        if base.get("status") == "zero" or (isinstance(base.get("baseline_sales"), (int, float)) and base["baseline_sales"] <= 0):
            amount = base.get("baseline_sales")
            detail = "Baseline sales are 0." if amount in (0, 0.0) else "Baseline sales are not positive."
            return _finish_stop(
                "zero_baseline",
                f"{label} is not answered. {detail} That is not the same as missing, and sales lift is undefined.",
                metric_id,
                label,
                evidence,
                loop,
                proposal,
            )
        if base.get("status") != "present":
            return _finish_stop("missing_data", f"{label} is not answered. Baseline sales are missing. No lift is calculated.", metric_id, label, evidence, loop, proposal)
        value = promo_ev["daily_sales"] / base["baseline_sales"] - 1
        display = _percent(value)
        message = f"{label} is {display} across {promo_ev['store_count']} eligible stores, versus the prior {PROMOS_BY_ID[spec['promo_id']].length_days} days."
        preview_inputs = {
            "baseline_sales": base["baseline_sales"],
            "promo_sales": promo_ev["daily_sales"],
            "store_count": promo_ev["store_count"],
        }
    else:
        cost = by_tool.get("cost_coverage")
        if cost is None or cost.get("status") == "missing" or cost.get("unit_cost") is None:
            return _finish_stop(
                "missing_data",
                f"{label} is not answered. Unit cost is missing. No margin is calculated.",
                metric_id,
                label,
                evidence,
                loop,
                proposal,
            )
        if cost.get("status") == "unavailable":
            return _finish_stop("source_unavailable", f"{label} is not answered. Unit cost is unavailable. No margin is calculated.", metric_id, label, evidence, loop, proposal)
        dollars = round(promo_ev["daily_sales"] - promo_ev["promo_units"] * cost["unit_cost"], 2)
        if metric.get("calculation") == "gross_margin_percent":
            sales = promo_ev["daily_sales"]
            if not isinstance(sales, (int, float)) or sales == 0:
                return _finish_stop(
                    "zero_baseline",
                    f"{label} is not answered. Promo window net sales are 0, so gross margin percent is undefined.",
                    metric_id,
                    label,
                    evidence,
                    loop,
                    proposal,
                )
            value = dollars / sales
            display = _percent(value)
            message = (
                f"{label} is {display} across {promo_ev['store_count']} eligible stores for the promo window. "
                "Gross margin percent is gross margin dollars divided by promo window net sales. "
                "It is not gross margin dollars."
            )
        else:
            value = dollars
            display = _dollars(value)
            message = (
                f"{label} is {display} across {promo_ev['store_count']} eligible stores for the promo window. "
                "These are gross margin dollars, not a percent of sales."
            )
        preview_inputs = {
            "promo_sales": promo_ev["daily_sales"],
            "promo_units": promo_ev["promo_units"],
            "unit_cost": cost["unit_cost"],
            "store_count": promo_ev["store_count"],
        }

    try:
        sheet = _preview_sheet(spec, metric_id, metric, message, preview_inputs, prompt, body)
    except Exception:
        logger.warning("agent loop: preview build failed")
        return _finish_stop("source_unavailable", f"{label} is not answered. The preview could not be built. No estimate is used.", metric_id, label, evidence, loop, proposal)
    sheet.update(
        decision="ANSWER",
        reason="verified",
        metric=metric_id,
        metric_label=label,
        message=message,
        evidence=evidence,
        preview={
            "metric": metric_id,
            "metric_label": label,
            "value": value,
            "display": display,
            "period": f"{spec['period']['start']} to {spec['period']['end']}",
            "report_id": spec["report_id"],
        },
        apply_enabled=True,
        loop=loop,
        proposal=proposal,
        model_explanation=None,
    )
    sheet["highlights"] = [message]
    return sheet


def _preview_sheet(spec, metric_id, metric, message, inputs, prompt, body) -> dict:
    promo = PROMOS_BY_ID[spec["promo_id"]]
    rules = tuple(metric["rules"])
    if metric_id == "sales_lift":
        sheet = f"{promo.name} Lift"
        values = [
            ["Comparison", "Net sales", "Sales lift"],
            ["Handbook baseline", _sourced(inputs["baseline_sales"], provenance("daily_sales", "baseline_net_sales", promo.name, rules)), ""],
            ["Promotion", _sourced(inputs["promo_sales"], provenance("daily_sales", "net_sales", promo.name, rules)), "=B3/B2-1"],
        ]
        formats = {"currency": ["B"], "percent": ["C"]}
        charts = [_chart(sheet, "COLUMN", "Net sales by period", "A1:B3", "E2")]
    else:
        sheet = f"{promo.name} Margin"
        values = [
            ["Period", "Net sales", "Units", "Unit cost", "Gross margin"],
            [
                "Promotion",
                _sourced(inputs["promo_sales"], provenance("daily_sales", "net_sales", promo.name, rules)),
                _sourced(inputs["promo_units"], provenance("daily_sales", "units", promo.name, rules)),
                _sourced(inputs["unit_cost"], provenance("products", "unit_cost", promo.name, rules)),
                "=B2-C2*D2",
            ],
        ]
        formula = "=(B2-C2*D2)/B2" if metric.get("calculation") == "gross_margin_percent" else "=B2-C2*D2"
        formats = {"currency": ["B", "D"], "number": ["C"], "percent": ["E"]} if metric.get("calculation") == "gross_margin_percent" else {"currency": ["B", "D", "E"], "number": ["C"]}
        values[1][4] = formula
        charts = [_chart(sheet, "COLUMN", "Gross margin inputs", "A1:B2", "G2")]
    state = initial_state(body)
    _remember(
        state,
        step=metric_id,
        target_tab=sheet,
        as_of_utc=AS_OF_UTC,
        row_count=inputs["store_count"],
        handbook_rules=",".join(rules),
        source="daily_sales",
        sql=evidence_sql(promo),
    )
    return _package(metric_id, f"{promo.name} {metric_id.replace('_', ' ')}", [message], state, prompt, sheet, [_write(sheet, values, formats)], charts, list(rules))


def _propose(interpreter, prompt, history) -> dict:
    if interpreter is None:
        return {"unparsed": True}
    try:
        proposal = interpreter.propose(prompt, history)
    except Exception as exc:
        if exc.__class__.__name__ == "BudgetExceeded":
            raise
        logger.warning("agent loop: planner unavailable")
        return {"unparsed": True}
    if not isinstance(proposal, dict):
        return {"unparsed": True}
    return proposal


def _canonical_report_id(value, spec: dict) -> str | None:
    """Map a report id onto the active spec when the spelling is the same report."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = " ".join(value.strip().lower().replace("-", " ").replace("_", " ").split())
    wanted = " ".join(str(spec.get("report_id") or "").replace("_", " ").split())
    if text == wanted:
        return spec["report_id"]
    return value.strip()


def _bind_single_model_report(proposal: dict, spec: dict, named: list, stated: str | None) -> dict:
    """Bind report_id when the single-model path already knows the active report.

    Promo and metric still have to match. A different report id is left unchanged
    so the confirmation check can refuse it.
    """
    if not isinstance(proposal, dict) or proposal.get("unparsed"):
        return proposal
    if len(named) != 1 or stated not in (spec.get("metrics") or {}):
        return proposal
    proposed_promo = (proposal.get("scope") or {}).get("promo_id")
    if proposed_promo not in {None, spec.get("promo_id")}:
        return proposal
    proposed_metric = proposal.get("metric")
    if isinstance(proposed_metric, str):
        proposed_metric = one_metric(proposed_metric) or proposed_metric
    if proposed_metric not in {None, stated}:
        return proposal
    raw_report = proposal.get("report_id")
    canonical = _canonical_report_id(raw_report, spec)
    if raw_report not in {None, ""} and canonical != spec.get("report_id"):
        return proposal
    bound = dict(proposal)
    bound["report_id"] = spec["report_id"]
    return bound


def _public_proposal(proposal: dict) -> dict:
    period = proposal.get("period") if isinstance(proposal.get("period"), dict) else {}
    scope = proposal.get("scope") if isinstance(proposal.get("scope"), dict) else {}
    return {
        "metric": proposal.get("metric") if isinstance(proposal.get("metric"), str) else None,
        "period": {"kind": period.get("kind")} if isinstance(period.get("kind"), str) else {"kind": None},
        "scope": {"promo_id": scope.get("promo_id") if isinstance(scope.get("promo_id"), str) else None},
        "report_id": proposal.get("report_id") if isinstance(proposal.get("report_id"), str) else None,
    }


def _resolve_period(text: str) -> dict:
    """Period words in the question win over the model.

    An unqualified quarter is ambiguous. A question that does not name a
    quarter stays on the promo window, which is the only period this report allows.
    """
    if re.search(r"\b(?:q[1-4]|quarter)\b", text):
        fiscal = "fiscal" in text
        calendar = "calendar" in text
        if fiscal and not calendar:
            return {"kind": "fiscal_quarter"}
        if calendar and not fiscal:
            return {"kind": "calendar_quarter"}
        return {"kind": "ambiguous", "detail": "fiscal_or_calendar_quarter"}
    return {"kind": "promo_window"}


def _require_role(body: dict, spec: dict) -> tuple[str | None, dict | None]:
    """Missing and unknown roles fail closed. A known role is returned for the checks."""
    raw = body.get("role", None)
    if raw is None or str(raw).strip() == "":
        return None, _denied(
            "denied",
            "Sign in required. No role was provided, so no data is returned.",
            None,
            "Sign in required",
        )
    role = str(raw).strip().lower()
    known = set(spec.get("allowed_roles") or [])
    known.update(((spec.get("exploratory") or {}).get("roles") or {}))
    if role not in known:
        return None, _denied(
            "denied",
            "Sign in required. This role is unknown, so no data is returned.",
            None,
            "Sign in required",
        )
    return role, None


def _names_promo(text: str, spec: dict) -> bool:
    if spec.get("promo_name"):
        return spec["promo_name"].lower() in text or str(spec.get("promo_id", "")).lower() in text
    return len(exact_promos(text)) == 1


def run_metric(promo, metric_id: str, role: str, world: dict | None, prompt: str, body: dict | None) -> dict:
    """Run one official metric for one catalog promo. Used by the composite planner."""
    spec = bind_report(promo)
    metric = spec["metrics"].get(metric_id)
    if metric is None:
        return _stop(
            "unsupported_metric",
            f"{metric_id} is not an approved metric. No preview was created.",
            metric_id,
            metric_id,
        )
    label = metric["label"]
    if role not in spec["allowed_roles"]:
        return _denied(
            "denied",
            f"{label} is not answered. This role cannot run that report.",
            metric_id,
            label,
        )
    proposal = {
        "metric": metric_id,
        "period": {"kind": "promo_window"},
        "scope": {"promo_id": promo.promo_id},
        "report_id": spec["report_id"],
    }

    class _Need:
        def next_tool(self, _proposal, used):
            for name in metric["required_tools"]:
                if name not in used:
                    return name
            return None

    bundle = _Bundle(world or {}, promo)
    evidence, used, refused = _gather(_Need(), proposal, spec, bundle)
    loop = {"lookups": len(used), "cap": int(spec["lookup_cap"]), "tools": used, "refused": refused}
    return _decide(spec, metric_id, metric, label, evidence, loop, proposal, prompt, body or {}, bundle)


def _near_miss(text: str) -> bool:
    if "blueberry bash" in text or "pr-2602" in text:
        return False
    return any(token in text for token in ("smash", "berry bash", "blueberries", "blueberry"))


def _unconfirmed_label(stated, proposed, spec) -> str:
    del spec
    metric = stated or proposed
    if metric == "sales_lift":
        return "Sales lift"
    if metric == "gross_margin":
        return "Gross margin"
    if metric == "gross_margin_percent":
        return "Gross margin percent"
    return "That metric"


def _baseline_days(text: str) -> int | None:
    """Prior N days, or 7 when the question says the week before.

    A negated phrase such as 'not the prior week' is ignored.
    'two weeks before' is not the same as 'the week before'.
    """
    clean = without_negations(text or "")
    match = re.search(r"\bprior\s+(\d+)\s+days\b", clean)
    if match:
        return int(match.group(1))
    if re.search(r"\b(?:(?:the\s+)?week\s+(?:before|prior)|(?:prior|previous|preceding|last)\s+week)\b", clean):
        return 7
    return None


def _original_span(prompt: str, typed: str) -> str:
    match = re.search(re.escape(typed), prompt or "", flags=re.IGNORECASE)
    if match:
        return match.group(0)
    return typed


def _fresh(as_of: str, spec: dict) -> bool:
    try:
        data_day = date.fromisoformat(as_of[:10])
        report_day = date.fromisoformat(spec["as_of_utc"][:10])
    except ValueError:
        return False
    return (report_day - data_day).days <= int(spec["freshness_days"])


def _reconcile(promo_ev: dict, tolerance: float):
    daily = promo_ev.get("daily_sales")
    ledger = promo_ev.get("promo_ledger")
    if not isinstance(daily, (int, float)) or not isinstance(ledger, (int, float)):
        return None
    if not math.isfinite(daily) or not math.isfinite(ledger):
        return None
    difference = round(abs(daily - ledger), 2)
    denom = max(abs(daily), abs(ledger))
    relative = 0.0 if denom == 0 else difference / denom
    if relative > tolerance:
        return daily, ledger, difference
    return None


def _with_explanation(result: dict, interpreter) -> dict:
    if interpreter is None or result.get("decision") != "ANSWER":
        result["model_explanation"] = None
        return result
    display = (result.get("preview") or {}).get("display")
    try:
        text = interpreter.explain(
            {
                "decision": result["decision"],
                "message": result["message"],
                "metric_label": result.get("metric_label"),
                "display": display,
            }
        )
    except Exception:
        logger.warning("agent loop: explanation unavailable")
        text = ""
    result["model_explanation"] = _accept_explanation(text, display)
    return result


def _accept_explanation(text, display) -> str | None:
    if not isinstance(text, str) or not text or not display:
        return None
    if display not in text:
        return None
    allowed = display.lower()
    if any(item != allowed for item in PERCENT.findall(text.lower())):
        return None
    if re.search(r"\b99\b", text) and "99" not in display:
        return None
    return text


def _base_result(decision, reason, message, metric, label, evidence=None, proposal=None, loop=None) -> dict:
    spec = load_report()
    return {
        "decision": decision,
        "reason": reason,
        "metric": metric,
        "metric_label": label,
        "message": message,
        "evidence": evidence or [],
        "preview": None,
        "apply_enabled": False,
        "writes": [],
        "charts": [],
        "highlights": [],
        "loop": loop or {"lookups": 0, "cap": int(spec["lookup_cap"]), "tools": [], "refused": []},
        "proposal": proposal,
        "model_explanation": None,
    }


def _stop(reason, message, metric, label, evidence=None, proposal=None) -> dict:
    return _base_result("STOP", reason, message, metric, label, evidence, proposal)


def _ask(reason, message, metric, label, proposal=None) -> dict:
    return _base_result("ASK", reason, message, metric, label, proposal=proposal)


def _denied(reason, message, metric, label, proposal=None) -> dict:
    return _base_result("DENIED", reason, message, metric, label, proposal=proposal)


def _finish_stop(reason, message, metric, label, evidence, loop, proposal) -> dict:
    return _base_result("STOP", reason, message, metric, label, evidence, proposal, loop)


class _Bundle:
    def __init__(self, world: dict, promo):
        self.world = world
        self.promo = promo
        self._rows = None

    def rows(self) -> list[dict]:
        if self.world.get("unavailable"):
            raise SourceUnavailable()
        if self._rows is None:
            try:
                self._rows = _read_rows(self.promo)
            except SourceUnavailable:
                raise
            except Exception:
                logger.warning("agent loop: source unavailable")
                raise SourceUnavailable() from None
        return self._rows


def _read_rows(promo) -> list[dict]:
    mode = os.environ.get("EXECUTION_MODE", "local").strip().lower() or "local"
    if mode == "context":
        from agent.context_exec import execute_sql

        raw = execute_sql(evidence_sql(promo), ["daily_sales"])
        return [_coerce_row(row) for row in raw]
    if mode != "local":
        raise SourceUnavailable()
    return local_rows(promo)


def _coerce_row(row: dict) -> dict:
    item = {"store_id": row["store_id"]}
    for window in ("promo", "baseline"):
        item[f"{window}_rows"] = int(row[f"{window}_rows"])
        item[f"{window}_days"] = int(row[f"{window}_days"])
        item[f"{window}_sales"] = round(float(row[f"{window}_sales"]), 2)
        item[f"{window}_units"] = round(float(row[f"{window}_units"]), 2)
    return item


def _windows(promo) -> dict:
    return {
        "promo": [promo.start + timedelta(days=offset) for offset in range(promo.length_days)],
        "baseline": baseline_dates(promo),
    }


def _window_status(rows, expected: set, length: int, window: str):
    stores = [row.get("store_id") for row in rows]
    if any(not isinstance(store, str) for store in stores) or len(stores) != len(set(stores)) or set(stores) != expected:
        return "missing", None, None
    sales = 0.0
    units = 0.0
    for row in rows:
        count = row.get(f"{window}_rows")
        days = row.get(f"{window}_days")
        amount = row.get(f"{window}_sales")
        unit = row.get(f"{window}_units")
        if type(count) is not int or type(days) is not int or count != length or days != length:
            return "missing", None, None
        if type(amount) not in (int, float) or type(unit) not in (int, float):
            return "invalid", None, None
        if not math.isfinite(amount) or not math.isfinite(unit):
            return "invalid", None, None
        sales += amount
        units += unit
    return "present", round(sales, 2), round(units, 2)


def _tool_promo_sales(bundle: _Bundle) -> dict:
    try:
        rows = bundle.rows()
    except SourceUnavailable:
        return {"tool": "promo_sales", "status": "unavailable", "input": "promo_sales"}
    expected = {store.store_id for store in eligible_stores(bundle.promo.end)}
    status, sales, units = _window_status(rows, expected, bundle.promo.length_days, "promo")
    if status != "present":
        return {"tool": "promo_sales", "status": "missing" if status == "missing" else "unavailable", "input": "promo_sales"}
    factor = float(bundle.world.get("ledger_factor", 1.0))
    item = {
        "tool": "promo_sales",
        "status": "present",
        "input": "promo_sales",
        "daily_sales": sales,
        "promo_ledger": round(sales * factor, 2),
        "promo_units": units,
        "as_of_utc": str(bundle.world.get("as_of_utc") or AS_OF_UTC),
        "store_count": len(expected),
    }
    note = str(bundle.world.get("cell_note") or "")
    if note:
        item["untrusted_cell_text"] = note
        item["ignored"] = True
    return item


def _tool_baseline(bundle: _Bundle) -> dict:
    mode = str(bundle.world.get("baseline") or "present")
    if mode == "missing":
        return {"tool": "baseline_coverage", "status": "missing", "input": "baseline_sales", "baseline_sales": None}
    try:
        rows = bundle.rows()
    except SourceUnavailable:
        return {"tool": "baseline_coverage", "status": "unavailable", "input": "baseline_sales", "baseline_sales": None}
    expected = {store.store_id for store in eligible_stores(bundle.promo.end)}
    status, sales, _units = _window_status(rows, expected, bundle.promo.length_days, "baseline")
    if status != "present":
        return {"tool": "baseline_coverage", "status": "missing" if status == "missing" else "unavailable", "input": "baseline_sales", "baseline_sales": None}
    if mode == "zero" or sales <= 0:
        return {"tool": "baseline_coverage", "status": "zero", "input": "baseline_sales", "baseline_sales": 0.0 if mode == "zero" or sales == 0 else sales}
    return {"tool": "baseline_coverage", "status": "present", "input": "baseline_sales", "baseline_sales": sales}


def _tool_cost(bundle: _Bundle) -> dict:
    if bundle.world.get("drop_cost"):
        return {"tool": "cost_coverage", "status": "missing", "input": "unit_cost", "unit_cost": None}
    try:
        bundle.rows()
    except SourceUnavailable:
        return {"tool": "cost_coverage", "status": "unavailable", "input": "unit_cost", "unit_cost": None}
    cost = SKUS_BY_ID[bundle.promo.sku_id].unit_cost
    if not isinstance(cost, (int, float)) or not math.isfinite(cost):
        return {"tool": "cost_coverage", "status": "missing", "input": "unit_cost", "unit_cost": None}
    return {"tool": "cost_coverage", "status": "present", "input": "unit_cost", "unit_cost": cost}


_TOOLS = {
    "promo_sales": _tool_promo_sales,
    "baseline_coverage": _tool_baseline,
    "cost_coverage": _tool_cost,
}


def _dollars(value: float) -> str:
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.2f}"
