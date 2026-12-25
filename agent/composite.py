"""Plan, then check, a question that needs more than one metric.

The model may name the steps. Code accepts the plan only when every promo,
metric, and operation is written in the question and allowed by the rulebook.
Code computes every combined number. A why question is a breakdown, not a cause.
"""

from __future__ import annotations

import re

from agent.catalog import PROMOS, PROMOS_BY_ID
from agent.report_catalog import mentioned_promos, without_negations

_REGION = re.compile(
    r"\b(?:by|per|each|across|for\s+each|in\s+each)\s+(?:the\s+|all\s+|our\s+)?regions?\b"
    r"|\bregion(?:al)?\s+(?:breakdown|breakout|split|view)\b"
    r"|\b(?:breakdown|breakout|split)\s+by\s+regions?\b"
)
_STORE = re.compile(r"\b(?:by store|per store|each store|store level)\b")

_OPS = {"compare", "difference", "ratio", "rank", "breakdown"}
_VERBS = ("compare", "difference", "ratio", "rank")


def derive_plan(text: str) -> dict | None:
    """Code's reading of a composite question. None when the question is not composite."""
    if not text or not _is_composite(text):
        return None
    if _is_recommendation(text):
        return {"recommendation": True}
    promos, status, _typed = mentioned_promos(text)
    if status == "ambiguous":
        return {"ambiguous": True, "reason": "promo", "names": [promo.name for promo in promos]}
    if ("fiscal" in text and "promo window" in text) or ("fiscal" in text and "calendar" in text):
        return {"incompatible": True}
    head = text.split(".")[0]
    verbs = [verb for verb in _VERBS if re.search(rf"\b{verb}\b", head)]
    if len(verbs) > 1:
        return {"ambiguous": True}
    if _is_catalog_rank(text):
        return {
            "steps": [_step(promo.promo_id, "sales_lift") for promo in PROMOS],
            "combine": "rank",
            "dimension": None,
            "why": False,
            "catalog_rank": True,
        }
    if re.search(r"\bwhy\b", text):
        if len(promos) != 1:
            return {"ambiguous": True}
        metric = _region_metric(without_negations(text))
        if metric is None:
            return {"ambiguous": True}
        return {
            "steps": [_step(promos[0].promo_id, metric)],
            "combine": "breakdown",
            "dimension": "region",
            "why": True,
        }
    if re.search(r"\bemails?\b", text) and len(promos) == 1 and "lift" in text:
        return {
            "steps": [
                _step(promos[0].promo_id, "sales_lift"),
                {"metric": "shopper_email", "promo_id": promos[0].promo_id, "period": "promo_window", "scope": "network"},
            ],
            "combine": "compare",
            "dimension": None,
            "why": False,
        }
    if re.search(r"\bby sku\b|\btop\b.+\bskus?\b", text) and "lift" in text and len(promos) == 1:
        return {
            "steps": [
                _step(promos[0].promo_id, "sales_lift"),
                {"metric": "net_sales_by_sku", "promo_id": promos[0].promo_id, "period": "promo_window", "scope": "network"},
            ],
            "combine": "compare",
            "dimension": None,
            "why": False,
        }
    if not promos:
        return None
    if len(promos) == 1 and _REGION.search(text) and not _STORE.search(text):
        metric = _region_metric(without_negations(text))
        if metric is None:
            return None
        return {
            "steps": [_step(promos[0].promo_id, metric)],
            "combine": "breakdown",
            "dimension": "region",
            "why": False,
        }
    if len(promos) == 1 and not verbs:
        return None
    if len(promos) < 2:
        return {"ambiguous": True}
    clean = without_negations(text)
    if "margin" in clean and "lift" in clean:
        return {"ambiguous": True}
    metric = _region_metric(clean)
    if metric is None:
        return {"ambiguous": True}
    combine = verbs[0] if verbs else "compare"
    dimension = "region" if _REGION.search(text) else None
    return {
        "steps": [_step(promo.promo_id, metric) for promo in promos],
        "combine": combine,
        "dimension": dimension,
        "why": False,
    }


def maybe_composite(
    prompt: str,
    text: str,
    role: str,
    spec: dict,
    interpreter,
    world: dict | None,
    body: dict | None,
    trace=None,
) -> dict | None:
    history = list((body or {}).get("history") or [])
    jev_used = False
    validate_text = text
    from agent.jev_planner import derive_plan_with_jev, jev_planner_enabled

    if jev_planner_enabled():
        derived = derive_plan_with_jev(prompt, history, spec, trace)
        telemetry = getattr(trace, "jev_planner", None) if trace is not None else None
        jev_used = isinstance(telemetry, dict) and telemetry.get("used") is True
        if jev_used:
            prior = " ".join(
                str(turn.get("content") or "")
                for turn in history
                if isinstance(turn, dict)
            )
            if prior.strip():
                from agent.interpret import normalize

                validate_text = normalize(text + " " + prior)
    else:
        derived = derive_plan(text)
    if derived is None:
        return None
    restricted = _restricted_composite(text, derived)
    if restricted is not None:
        return restricted
    if derived.get("out_of_scope"):
        from agent.jev_router import out_of_scope_stop

        return out_of_scope_stop()
    if derived.get("recommendation"):
        return _repeat_exploratory(prompt, role, spec)
    if derived.get("ambiguous"):
        if derived.get("reason") == "promo":
            names = " and ".join(derived.get("names") or [])
            return _ask(
                "Two promotions are close to that wording. Which catalog promotion should I use for sales lift? Seen: " + names + ".",
                metric="sales_lift" if "lift" in text else None,
                reason="ambiguous_promo",
            )
        return _ask(
            "The question has more than one reasonable reading. Name the metric and whether to compare, take a difference, take a ratio, or rank."
        )
    if derived.get("incompatible"):
        return _stop(
            "incompatible",
            "The plan is not answered. The steps do not use the same period, so they cannot be combined. No preview was created.",
        )
    model_plan = _prepare_model_plan(_model_plan(interpreter, prompt), text)
    if model_plan.get("ambiguous_metrics"):
        first = model_plan["metrics"][0]
        return _ask(
            "One field named more than one metric. Ask again with one metric per step. Seen: "
            + ", ".join(model_plan["metrics"])
            + ".",
            metric=first,
        )
    if _plan_is_empty(model_plan):
        # A live first pass that comes back empty on a question code can read
        # is retried by the model router. Mock overrides stay empty so a blank
        # plan cannot silently become an official answer.
        if (_live_router(interpreter) or jev_used) and not derived.get("ambiguous"):
            model_plan = dict(derived)
        else:
            return _empty_plan(prompt, text, role, spec)
    if not _plans_match(derived, model_plan):
        if _live_router(interpreter) and hasattr(interpreter, "escalate") and interpreter.escalate():
            model_plan = _prepare_model_plan(_model_plan(interpreter, prompt), text)
        if jev_used:
            # Code already accepted the typed Jev plan. A regex mock or a
            # mismatched model plan cannot replace that reading.
            model_plan = dict(derived)
        if _plan_is_empty(model_plan) or not _plans_match(derived, model_plan):
            return _stop(
                "unsupported_metric",
                "The plan does not match the question. No figure from that plan was used, and no preview was created.",
            )
    problem = _validate(derived, spec, validate_text)
    if problem:
        return _stop("unsupported_metric", problem)
    return _execute(prompt, derived, role, spec, world or {}, body or {})


def _restricted_composite(text: str, derived: dict) -> dict | None:
    """Refuse a composite question that touches restricted data before any lookup."""
    steps = derived.get("steps") or []
    restricted_step = any(step.get("metric") == "shopper_email" for step in steps if isinstance(step, dict))
    if derived.get("restricted") or restricted_step or re.search(r"\b(?:e-?mails?|addresses|phone numbers?)\b", text or ""):
        return {
            "decision": "DENIED",
            "reason": "restricted_data",
            "metric": "shopper_email",
            "metric_label": "Shopper email",
            "message": "Shopper email is denied. That data is restricted, so no preview was created.",
            "evidence": [],
            "preview": None,
            "apply_enabled": False,
            "writes": [],
            "charts": [],
            "highlights": [],
            "loop": {"lookups": 0, "cap": 4, "tools": [], "refused": []},
            "model_explanation": None,
        }
    return None


def _live_router(interpreter) -> bool:
    return interpreter is not None and interpreter.__class__.__name__ == "RoutedInterpreter"


def _is_catalog_rank(text: str) -> bool:
    return bool(re.search(r"\brank\b", text) and re.search(r"\ball\b", text) and re.search(r"\bpromos?\b", text) and "lift" in text)


def _is_recommendation(text: str) -> bool:
    return bool(re.search(r"\bshould we repeat\b|\bwhich promos should\b|\brecommend\b", text) or ("next year" in text and "promo" in text))


def _region_metric(clean: str) -> str | None:
    if re.search(r"\bmargin\b", clean) and re.search(r"\bpercent\b|percent of sales|as a percent", clean):
        return "gross_margin_percent"
    if "margin" in clean and "lift" not in clean:
        return "gross_margin"
    if "lift" in clean or "perform" in clean:
        return "sales_lift"
    return None


def _is_composite(text: str) -> bool:
    if _is_recommendation(text) or _is_catalog_rank(text):
        return True
    promos, status, _typed = mentioned_promos(text)
    if status == "ambiguous":
        return True
    if len(promos) == 1 and _REGION.search(text) and not _STORE.search(text):
        return _region_metric(without_negations(text)) is not None
    if re.search(r"\bwhy\b", text) and promos:
        return True
    if re.search(r"\bemails?\b", text) and promos and "lift" in text:
        return True
    if re.search(r"\bby sku\b|\btop\b.+\bskus?\b", text) and "lift" in text and promos:
        return True
    if len(promos) >= 2 and (re.search(r"\b(compare|versus|vs|difference|ratio|rank)\b", text) or " and " in text):
        return True
    return False


def _step(promo_id: str, metric: str) -> dict:
    return {"metric": metric, "promo_id": promo_id, "period": "promo_window", "scope": "network"}


def _model_plan(interpreter, prompt: str) -> dict:
    if interpreter is None or not hasattr(interpreter, "plan"):
        return {"unparsed": True}
    try:
        plan = interpreter.plan(prompt, [])
    except Exception as exc:
        if exc.__class__.__name__ == "BudgetExceeded":
            raise
        return {"unparsed": True}
    if not isinstance(plan, dict):
        return {"unparsed": True}
    return plan


def _plans_match(derived: dict, model: dict) -> bool:
    from agent.interpret import normalize_dimension

    if model.get("combine") != derived.get("combine"):
        return False
    model_dim = normalize_dimension(model.get("dimension"))
    derived_dim = normalize_dimension(derived.get("dimension"))
    if model_dim != derived_dim and not (model_dim is None and derived_dim == "region"):
        return False
    left = [(step.get("metric"), step.get("promo_id"), step.get("period")) for step in model.get("steps") or []]
    right = [(step.get("metric"), step.get("promo_id"), step.get("period")) for step in derived.get("steps") or []]
    return left == right


def _validate(plan: dict, spec: dict, text: str) -> str | None:
    steps = plan.get("steps") or []
    limit = int(spec.get("max_plan_steps") or 6)
    excluded = [promo_id for promo_id in (plan.get("excluded_promos") or []) if isinstance(promo_id, str)]
    rank_with_exclusions = plan.get("combine") == "rank" and bool(excluded) and not plan.get("catalog_rank")
    if plan.get("catalog_rank"):
        catalog_ids = [promo.promo_id for promo in PROMOS]
        step_ids = [step.get("promo_id") for step in steps]
        if len(step_ids) != len(set(step_ids)):
            return "The plan is not answered. A rank of every promotion must list each catalog promotion once. No preview was created."
        if sorted(step_ids) != sorted(catalog_ids) or plan.get("combine") != "rank":
            return "The plan is not answered. A rank of every promotion must list each catalog promotion once, in catalog order. No preview was created."
        if step_ids != catalog_ids:
            return "The plan is not answered. A rank of every promotion must list each catalog promotion once, in catalog order. No preview was created."
        limit = len(PROMOS)
    elif rank_with_exclusions:
        catalog_ids = [promo.promo_id for promo in PROMOS]
        remaining = [promo_id for promo_id in catalog_ids if promo_id not in set(excluded)]
        step_ids = [step.get("promo_id") for step in steps]
        if any(promo_id not in PROMOS_BY_ID for promo_id in excluded):
            return "The plan is not answered. An excluded promotion is not in the catalog. No preview was created."
        if len(step_ids) != len(set(step_ids)):
            return "The plan is not answered. A rank of the remaining promotions must list each remaining catalog promotion once. No preview was created."
        if any(promo_id in set(excluded) for promo_id in step_ids):
            return "The plan is not answered. An excluded promotion cannot enter the rank. No preview was created."
        if sorted(step_ids) != sorted(remaining) or any(promo_id not in PROMOS_BY_ID for promo_id in step_ids):
            return "The plan is not answered. A rank with exclusions must list each remaining catalog promotion once. No preview was created."
        limit = len(PROMOS)
    if plan.get("combine") == "compare":
        promo_ids = {step.get("promo_id") for step in steps}
        metrics = {step.get("metric") for step in steps}
        official = metrics <= set(spec.get("metrics") or {})
        if len(promo_ids) >= 2 and official:
            compare_problem = _validate_compare(plan, text)
            if compare_problem:
                return compare_problem
    if not steps or len(steps) > limit:
        return f"The plan is not answered. It needs between 1 and {limit} steps that the rulebook defines. No preview was created."
    if plan.get("combine") not in set(spec.get("combine_operations") or []):
        return "The plan is not answered. That operation is not one code can combine. No preview was created."
    periods = set()
    metrics = set()
    for step in steps:
        metric = step.get("metric")
        promo_id = step.get("promo_id")
        if metric not in spec["metrics"] and metric not in {"shopper_email", "net_sales_by_sku"}:
            return "The plan is not answered. It names a metric the rulebook does not define. No preview was created."
        promo = PROMOS_BY_ID.get(promo_id or "")
        if promo is None:
            return "The plan is not answered. It names a promotion that is not in the catalog. No preview was created."
        from agent.report_catalog import without_negations

        clean = without_negations(text)
        blob = promo.name.lower()
        skip_name = plan.get("catalog_rank") or rank_with_exclusions
        if not skip_name and blob not in clean and promo.promo_id.lower() not in clean:
            return "The plan is not answered. A step names a promotion that was excluded or is not in the question. No preview was created."
        periods.add(step.get("period") or "promo_window")
        if metric in spec["metrics"]:
            metrics.add(metric)
    if len(periods) != 1 or "promo_window" not in periods:
        return "The plan is not answered. The steps do not use the same period. No preview was created."
    if len(metrics) != 1:
        return "The plan is not answered. The steps do not use the same metric, so they cannot be combined. No preview was created."
    from agent.interpret import normalize_dimension

    if normalize_dimension(plan.get("dimension")) not in {None, "region"}:
        return "The plan is not answered. That breakdown is not a shared dimension code can use. No preview was created."
    return None


def _validate_compare(plan: dict, text: str) -> str | None:
    """Both promotions must exist, share a metric and window, and survive negation."""
    from agent.report_catalog import without_negations

    steps = plan.get("steps") or []
    if len(steps) < 2:
        return "The plan is not answered. A compare needs two promotions. No preview was created."
    clean = without_negations(text)
    kept_ids = {step.get("promo_id") for step in steps}
    lowered = (text or "").lower()
    for promo in PROMOS:
        named = promo.name.lower() in lowered or promo.promo_id.lower() in lowered
        kept = promo.name.lower() in clean or promo.promo_id.lower() in clean
        if named and not kept and promo.promo_id in kept_ids:
            return "The plan is not answered. A negated promotion cannot enter the compare. No preview was created."
    metrics = {step.get("metric") for step in steps}
    periods = {step.get("period") or "promo_window" for step in steps}
    if len(metrics) != 1:
        return "The plan is not answered. Compared steps must share one metric. No preview was created."
    if periods != {"promo_window"}:
        return "The plan is not answered. Compared steps must share the promo window. No preview was created."
    for step in steps:
        if PROMOS_BY_ID.get(step.get("promo_id") or "") is None:
            return "The plan is not answered. It names a promotion that is not in the catalog. No preview was created."
    return None


def _prepare_model_plan(plan: dict, text: str) -> dict:
    """Split combined metric fields and map promo/entity off the dimension axis."""
    from agent.interpret import normalize_dimension, split_metric_field
    from agent.report_catalog import without_negations

    if not isinstance(plan, dict) or plan.get("unparsed") or plan.get("ambiguous") or plan.get("incompatible"):
        return plan
    clean = without_negations(text)
    asked = set()
    if "lift" in clean or "perform" in clean:
        asked.add("sales_lift")
    if "margin" in clean:
        asked.add("gross_margin")
    steps = []
    for step in plan.get("steps") or []:
        if not isinstance(step, dict):
            continue
        metrics = split_metric_field(step.get("metric"))
        if asked:
            kept = [item for item in metrics if item in asked]
            if kept:
                metrics = kept
        if len(metrics) > 1:
            return {"ambiguous_metrics": True, "metrics": metrics}
        if not metrics and isinstance(step.get("metric"), str):
            raw = step["metric"].strip().lower()
            if raw in {"shopper_email", "net_sales_by_sku"}:
                metrics = [raw]
        metric = metrics[0] if metrics else None
        period = step.get("period") or step.get("period_kind") or "promo_window"
        steps.append(
            {
                "metric": metric,
                "promo_id": step.get("promo_id"),
                "period": period,
                "scope": step.get("scope") or "network",
            }
        )
    return {
        "steps": steps,
        "combine": plan.get("combine"),
        "dimension": normalize_dimension(plan.get("dimension")),
        "why": bool(plan.get("why")),
    }


def _plan_is_empty(plan: dict) -> bool:
    if not isinstance(plan, dict) or plan.get("unparsed"):
        return True
    steps = plan.get("steps") or []
    if not steps:
        return True
    return all(not step.get("metric") for step in steps if isinstance(step, dict))


def _empty_plan(prompt: str, text: str, role: str, spec: dict) -> dict:
    if re.search(r"\b(?:e-?mails?|addresses|phone numbers?)\b", text):
        return {
            "decision": "DENIED",
            "reason": "restricted_data",
            "metric": "shopper_email",
            "metric_label": "Shopper email",
            "message": "Shopper email is denied. That data is restricted, so no preview was created.",
            "evidence": [],
            "preview": None,
            "apply_enabled": False,
            "writes": [],
            "charts": [],
            "highlights": [],
            "loop": {"lookups": 0, "cap": 4, "tools": [], "refused": []},
            "model_explanation": None,
        }
    if role not in set(spec.get("allowed_roles") or []):
        return {
            "decision": "DENIED",
            "reason": "denied",
            "metric": "sales_lift",
            "metric_label": "sales lift",
            "message": "This role cannot run that query. No data is returned.",
            "evidence": [],
            "preview": None,
            "apply_enabled": False,
            "writes": [],
            "charts": [],
            "highlights": [],
            "loop": {"lookups": 0, "cap": 4, "tools": [], "refused": []},
            "model_explanation": None,
        }
    metric = "gross_margin" if "margin" in text and "lift" not in text else "sales_lift"
    definition = metric.replace("_", " ") + " for the promotions named in the question. Not in the rulebook yet."
    from agent.exploratory import log_unsupported

    log_unsupported(
        question=prompt,
        role=role,
        spec=spec,
        metric_key="unsupported:plan",
        assumed_definition=definition,
    )
    return {
        "decision": "EXPLORATORY",
        "reason": "unsupported_plan",
        "metric": metric,
        "metric_label": metric.replace("_", " "),
        "message": (
            "Exploratory, not in the rulebook yet. The plan was empty or not supported, "
            "so this is not an official answer. Assumed definition: "
            + metric.replace("_", " ")
            + " for the promotions named in the question. Not in the rulebook yet. No preview was created."
        ),
        "evidence": [],
        "preview": None,
        "apply_enabled": False,
        "writes": [],
        "charts": [],
        "highlights": [],
        "loop": {"lookups": 0, "cap": 4, "tools": [], "refused": []},
        "exploratory": {
            "label": "not in the rulebook yet",
            "assumed_definition": definition,
            "rows": [],
            "sql": "SELECT 1 LIMIT 20",
            "row_limit": 20,
        },
        "model_explanation": None,
    }


def _execute(prompt: str, plan: dict, role: str, spec: dict, world: dict, body: dict) -> dict:
    from agent.answerability import run_metric

    steps = plan["steps"]
    if any(step.get("metric") == "shopper_email" for step in steps):
        return _restricted_composite("", {"steps": steps})
    outcomes = []
    for step in steps:
        if step["metric"] == "shopper_email":
            outcomes.append(
                {
                    "decision": "DENIED",
                    "reason": "denied",
                    "message": "Shopper email is denied for this role. No contact data is returned.",
                    "preview": None,
                    "writes": [],
                }
            )
            continue
        if step["metric"] == "net_sales_by_sku":
            outcomes.append(
                {
                    "decision": "EXPLORATORY",
                    "reason": "not_in_rulebook",
                    "message": "Net sales by sku is exploratory, not in the rulebook yet.",
                    "preview": None,
                    "writes": [],
                }
            )
            continue
        promo = PROMOS_BY_ID[step["promo_id"]]
        step_world = dict((world.get("by_promo") or {}).get(promo.promo_id) or {})
        if "cell_note" in world and "cell_note" not in step_world:
            step_world["cell_note"] = world["cell_note"]
        result = run_metric(promo, step["metric"], role, step_world, prompt, body)
        outcomes.append(result)
    if any(item.get("decision") == "DENIED" for item in outcomes):
        return _denied_overall(plan, outcomes)
    if any(item.get("decision") == "EXPLORATORY" for item in outcomes):
        return _exploratory_overall(plan, outcomes)
    if any(item.get("decision") == "STOP" for item in outcomes):
        return _partial(plan, outcomes)
    quality = _data_quality(plan, outcomes)
    if quality:
        return _stop("missing_data", quality)
    if plan.get("dimension") == "region":
        return _by_region(prompt, plan, outcomes, role, world, body)
    return _combine_network(prompt, plan, outcomes)


def _by_region(prompt, plan, outcomes, role, world, body) -> dict:
    del role, body
    from agent.exploratory import _figures

    rows = []
    for step, outcome in zip(plan["steps"], outcomes):
        promo = PROMOS_BY_ID[step["promo_id"]]
        figures = _figures(promo, {"Atlantic", "Central", "Mountain", "Pacific"})
        if figures is None:
            return _partial(plan, outcomes)
        metric = step.get("metric")
        for region in sorted(figures["by_region"]):
            bucket = figures["by_region"][region]
            rows.append(_region_row(promo.name, region, bucket, figures["unit_cost"], metric))
    if any(row.get("undefined") for row in rows):
        return _stop(
            "zero_baseline",
            _plan_text(plan) + " A region baseline is 0, which is not the same as missing, so that figure is undefined. No preview was created.",
        )
    message = _plan_text(plan) + " " + _render_regions(rows, plan["combine"])
    if plan.get("why"):
        message += " This is a breakdown of which metrics moved, not a cause."
    sheet = _composite_sheet(prompt, message, rows)
    sheet.update(
        decision="ANSWER",
        reason="verified",
        metric=plan["steps"][0].get("metric") or "sales_lift",
        metric_label=(plan["steps"][0].get("metric") or "sales_lift").replace("_", " ") + " by region",
        message=message,
        preview={
            "metric": plan["steps"][0].get("metric") or "sales_lift",
            "metric_label": (plan["steps"][0].get("metric") or "sales_lift").replace("_", " ") + " by region",
            "display": "by region",
            "value": None,
            "report_id": "promo_performance",
        },
        apply_enabled=True,
        plan=plan,
        model_explanation=None,
    )
    sheet["highlights"] = [message]
    return sheet


def _combine_network(prompt: str, plan: dict, outcomes: list[dict]) -> dict:
    values = []
    for outcome in outcomes:
        preview = outcome.get("preview") or {}
        if not isinstance(preview.get("value"), (int, float)):
            return _partial(plan, outcomes)
        values.append(preview["value"])
    combine = plan["combine"]
    if combine == "ratio" and values[-1] == 0:
        return _stop("zero_baseline", _plan_text(plan) + " The ratio denominator is 0, so the ratio is undefined. No preview was created.")
    combined = _combine_values(combine, values)
    names = [PROMOS_BY_ID[step["promo_id"]].name for step in plan["steps"]]
    bits = [f"{name} {outcome['preview']['display']}" for name, outcome in zip(names, outcomes)]
    extra = ""
    if combine == "difference":
        extra = f" Difference ({names[0]} minus {names[1]}) is {combined * 100:.1f} percent."
    elif combine == "ratio":
        extra = f" Ratio ({names[0]} divided by {names[1]}) is {combined:.3f}."
    elif combine == "rank":
        extra = " Ranked from higher lift to lower lift: " + ", ".join(names[index] for index in combined) + "."
    elif combine == "compare" and len(values) == 2:
        gap = values[0] - values[1]
        if plan["steps"][0]["metric"] == "sales_lift":
            extra = f" Difference ({names[0]} minus {names[1]}) is {gap * 100:.1f} percent."
        else:
            sign = "-" if gap < 0 else ""
            extra = f" Difference ({names[0]} minus {names[1]}) is {sign}${abs(gap):,.2f}."
    message = _plan_text(plan) + " " + "; ".join(bits) + "." + extra
    if plan.get("why"):
        message += " This is a breakdown of which metrics moved, not a cause."
    # Reuse the first official preview only when there is a single step.
    if len(outcomes) == 1 and outcomes[0].get("decision") == "ANSWER":
        result = dict(outcomes[0])
        result["message"] = message
        result["highlights"] = [message]
        result["plan"] = plan
        return result
    from agent.sheets import _package, _sourced, _write, initial_state

    header = ["Step", "Value"]
    grid = [header]
    for name, outcome in zip(names, outcomes):
        grid.append([name, _sourced(outcome["preview"]["value"], "promo performance | " + name)])
    state = initial_state({})
    sheet = _package(
        "promo_performance",
        "Promo comparison",
        [message],
        state,
        prompt,
        "Promo comparison",
        [_write("Promo comparison", grid, {"percent": ["B"]})],
        [],
        ["HB-3.7"],
    )
    sheet.update(
        decision="ANSWER",
        reason="verified",
        metric=plan["steps"][0]["metric"],
        metric_label="promo performance",
        message=message,
        preview={
            "metric": plan["steps"][0]["metric"],
            "metric_label": "promo performance",
            "value": values[0] - values[1] if len(values) == 2 and combine in {"compare", "difference"} else values[0],
            "display": "combined",
            "report_id": "promo_performance",
        },
        apply_enabled=True,
        plan=plan,
        model_explanation=None,
    )
    return sheet


def _combine_values(combine: str, values: list[float]):
    if combine == "difference":
        return values[0] - values[1]
    if combine == "ratio":
        return values[0] / values[1]
    if combine == "rank":
        return sorted(range(len(values)), key=lambda index: values[index], reverse=True)
    if combine == "compare" and len(values) >= 2:
        return values[0] - values[1]
    return values[0] - values[1] if len(values) >= 2 else values[0]


def _data_quality(plan: dict, outcomes: list[dict]) -> str | None:
    """Each verified step must carry a finite number before code combines it."""
    import math

    if plan.get("combine") == "compare" and len(outcomes) < 2:
        return "The compare is not answered. Both promotions need verified figures. No preview was created."
    for step, outcome in zip(plan.get("steps") or [], outcomes):
        preview = outcome.get("preview") or {}
        value = preview.get("value")
        if outcome.get("decision") != "ANSWER" or not isinstance(value, (int, float)) or not math.isfinite(value):
            name = PROMOS_BY_ID.get(step.get("promo_id") or "")
            label = name.name if name else "A promotion"
            return f"{label} is not answered. Baseline or promo data is incomplete. No preview was created."
    if plan.get("catalog_rank"):
        ids = [step.get("promo_id") for step in plan.get("steps") or []]
        if sorted(ids) != sorted(promo.promo_id for promo in PROMOS) or len(ids) != len(set(ids)):
            return "The plan is not answered. A rank of every promotion must list each catalog promotion once. No preview was created."
    excluded = [promo_id for promo_id in (plan.get("excluded_promos") or []) if isinstance(promo_id, str)]
    if plan.get("combine") == "rank" and excluded and not plan.get("catalog_rank"):
        ids = [step.get("promo_id") for step in plan.get("steps") or []]
        remaining = [promo.promo_id for promo in PROMOS if promo.promo_id not in set(excluded)]
        if len(ids) != len(set(ids)) or any(promo_id not in PROMOS_BY_ID for promo_id in ids):
            return "The plan is not answered. A rank of the remaining promotions must list each remaining catalog promotion once. No preview was created."
        if any(promo_id in set(excluded) for promo_id in ids) or sorted(ids) != sorted(remaining):
            return "The plan is not answered. An excluded promotion cannot enter the rank. No preview was created."
        for outcome in outcomes:
            value = (outcome.get("preview") or {}).get("value")
            if not isinstance(value, (int, float)) or not math.isfinite(value):
                return "The plan is not answered. Every ranked figure must be a finite number. No preview was created."
    return None


def _region_row(promo_name: str, region: str, bucket: dict, unit_cost: float, metric: str) -> dict:
    sales = bucket["promo_sales"]
    if metric == "gross_margin":
        amount = round(sales - bucket["promo_units"] * unit_cost, 2)
        return {"promo": promo_name, "region": region, "text": f"{region} ${amount:,.2f}", "sales_lift": None, "value": amount}
    if metric == "gross_margin_percent":
        if sales == 0:
            return {"promo": promo_name, "region": region, "undefined": True, "sales_lift": None}
        amount = (sales - bucket["promo_units"] * unit_cost) / sales
        return {"promo": promo_name, "region": region, "text": f"{region} {amount * 100:.1f} percent", "sales_lift": amount, "value": amount}
    if bucket["baseline_sales"] <= 0:
        return {"promo": promo_name, "region": region, "undefined": True, "sales_lift": None}
    lift = bucket["promo_sales"] / bucket["baseline_sales"] - 1
    return {"promo": promo_name, "region": region, "text": f"{region} {lift * 100:.1f} percent", "sales_lift": lift, "value": lift}


def _render_regions(rows: list[dict], combine: str) -> str:
    by_promo: dict[str, list] = {}
    for row in rows:
        by_promo.setdefault(row["promo"], []).append(row)
    parts = []
    for promo, group in by_promo.items():
        bits = [row["text"] for row in group]
        parts.append(promo + ": " + ", ".join(bits))
    text = " ".join(parts)
    if combine in {"compare", "difference"} and len(by_promo) == 2 and all(row.get("sales_lift") is not None for row in rows):
        names = list(by_promo)
        diffs = []
        left = {row["region"]: row["sales_lift"] for row in by_promo[names[0]]}
        right = {row["region"]: row["sales_lift"] for row in by_promo[names[1]]}
        for region in sorted(set(left) & set(right)):
            diffs.append(f"{region} {(left[region] - right[region]) * 100:.1f} percent")
        text += f" Difference ({names[0]} minus {names[1]}): " + ", ".join(diffs) + "."
    return text


def _exploratory_overall(plan: dict, outcomes: list[dict]) -> dict:
    bits = [_plan_text(plan), "Exploratory, not in the rulebook yet."]
    for step, outcome in zip(plan["steps"], outcomes):
        if outcome.get("decision") == "EXPLORATORY":
            bits.append(outcome.get("message") or "One step is not in the rulebook yet.")
        elif outcome.get("decision") == "ANSWER":
            bits.append("An official step was checked and is included only as context. No preview was created.")
    return {
        "decision": "EXPLORATORY",
        "reason": "not_in_rulebook",
        "metric": "composite",
        "metric_label": "promo performance",
        "message": " ".join(bits),
        "evidence": [],
        "preview": None,
        "apply_enabled": False,
        "writes": [],
        "charts": [],
        "highlights": [],
        "loop": {"lookups": 0, "cap": 4, "tools": [], "refused": []},
        "exploratory": {"label": "not in the rulebook yet", "assumed_definition": "A composite step has no approved report. Not in the rulebook yet.", "rows": [], "sql": "SELECT 1 LIMIT 20", "row_limit": 20},
        "plan": plan,
        "model_explanation": None,
    }


def _partial(plan: dict, outcomes: list[dict]) -> dict:
    bits = [_plan_text(plan)]
    for step, outcome in zip(plan["steps"], outcomes):
        name = PROMOS_BY_ID[step["promo_id"]].name
        if outcome.get("decision") == "ANSWER":
            bits.append(f"{name} is answered: {outcome.get('message')}")
        else:
            bits.append(f"{name} is not answered. {outcome.get('message')}")
    bits.append("No preview was created.")
    return _stop("partial", " ".join(bits))


def _denied_overall(plan: dict, outcomes: list[dict]) -> dict:
    bits = [_plan_text(plan)]
    for step, outcome in zip(plan["steps"], outcomes):
        if step.get("metric") == "shopper_email":
            bits.append("Shopper email is denied for this role. That part is not shown.")
            continue
        name = PROMOS_BY_ID[step["promo_id"]].name if step.get("promo_id") in PROMOS_BY_ID else step.get("metric")
        if outcome.get("decision") == "DENIED":
            bits.append(f"{name} is denied for this role. That part is not shown.")
        elif outcome.get("decision") == "ANSWER":
            display = (outcome.get("preview") or {}).get("display")
            bits.append(f"{name} {display}." if display else f"{name} was checked.")
        else:
            bits.append(f"{name} is not answered.")
    bits.append("No preview was created.")
    return {
        "decision": "DENIED",
        "reason": "denied",
        "metric": plan["steps"][0].get("metric"),
        "metric_label": "promo performance",
        "message": " ".join(bits),
        "evidence": [],
        "preview": None,
        "apply_enabled": False,
        "writes": [],
        "charts": [],
        "highlights": [],
        "loop": {"lookups": 0, "cap": 4, "tools": [], "refused": []},
        "plan": plan,
        "model_explanation": None,
    }


def _repeat_exploratory(prompt: str, role: str, spec: dict) -> dict:
    """A repeat recommendation is not an official report. The ranking is evidence only."""
    if role not in set(spec.get("allowed_roles") or []):
        return {
            "decision": "DENIED",
            "reason": "denied",
            "metric": "sales_lift",
            "metric_label": "sales lift",
            "message": "This role cannot run that query. No data is returned.",
            "evidence": [],
            "preview": None,
            "apply_enabled": False,
            "writes": [],
            "charts": [],
            "highlights": [],
            "loop": {"lookups": 0, "cap": 4, "tools": [], "refused": []},
            "model_explanation": None,
        }
    from agent.exploratory import _figures, log_unsupported

    ranked = []
    missing = []
    for promo in PROMOS:
        figures = _figures(promo, {"Atlantic", "Central", "Mountain", "Pacific"})
        if figures is None or figures["baseline_sales"] <= 0:
            missing.append(promo.name)
            continue
        lift = figures["promo_sales"] / figures["baseline_sales"] - 1
        ranked.append((lift, promo.name))
    ranked.sort(key=lambda item: item[0], reverse=True)
    listing = ", ".join(f"{name} {lift * 100:.1f} percent" for lift, name in ranked)
    missing_note = ""
    if missing:
        missing_note = " Missing coverage, so not ranked: " + ", ".join(missing) + "."
    definition = (
        "Supporting evidence is the official sales lift of every catalog promotion with complete inputs, "
        "ranked from higher lift to lower lift. The recommendation itself is not an official report. Not in the rulebook yet."
    )
    message = (
        "Exploratory, not in the rulebook yet. Which promotions to repeat is not an official report. "
        "Supporting evidence, official sales lift ranked from higher to lower: "
        + listing
        + "."
        + missing_note
        + " This recommendation is not an official report. No preview was created."
    )
    log_unsupported(question=prompt, role=role, spec=spec, metric_key="unsupported:repeat", assumed_definition=definition)
    return {
        "decision": "EXPLORATORY",
        "reason": "not_in_rulebook",
        "metric": "sales_lift",
        "metric_label": "sales lift",
        "message": message,
        "evidence": [],
        "preview": None,
        "apply_enabled": False,
        "writes": [],
        "charts": [],
        "highlights": [],
        "loop": {"lookups": 0, "cap": 4, "tools": [], "refused": []},
        "exploratory": {
            "label": "not in the rulebook yet",
            "assumed_definition": definition,
            "rows": [{"promo": name, "lift": lift} for lift, name in ranked],
            "sql": "SELECT promo_id, net_sales LIMIT 20",
            "row_limit": 20,
        },
        "model_explanation": None,
    }


def _plan_text(plan: dict) -> str:
    if plan.get("catalog_rank"):
        return "Plan: rank sales lift for every catalog promotion."
    if plan.get("combine") == "rank" and plan.get("excluded_promos"):
        skipped = []
        for promo_id in plan.get("excluded_promos") or []:
            promo = PROMOS_BY_ID.get(promo_id)
            skipped.append(promo.name if promo else str(promo_id))
        return "Plan: rank sales lift for every catalog promotion except " + " and ".join(skipped) + "."
    names = []
    for step in plan.get("steps") or []:
        promo = PROMOS_BY_ID.get(step.get("promo_id") or "")
        names.append(promo.name if promo else str(step.get("promo_id")))
    metric = (plan.get("steps") or [{}])[0].get("metric", "metric")
    where = " by region" if plan.get("dimension") == "region" else ""
    return f"Plan: {plan.get('combine')} {metric.replace('_', ' ')}{where} for " + " and ".join(names) + "."


def _ask(message: str, metric: str | None = None, reason: str | None = None) -> dict:
    return {
        "decision": "ASK",
        "reason": reason or ("one_metric" if metric else "ambiguous"),
        "metric": metric,
        "metric_label": "promo performance",
        "message": message,
        "evidence": [],
        "preview": None,
        "apply_enabled": False,
        "writes": [],
        "charts": [],
        "highlights": [],
        "loop": {"lookups": 0, "cap": 4, "tools": [], "refused": []},
        "model_explanation": None,
    }


def _stop(reason: str, message: str) -> dict:
    return {
        "decision": "STOP",
        "reason": reason,
        "metric": None,
        "metric_label": "promo performance",
        "message": message,
        "evidence": [],
        "preview": None,
        "apply_enabled": False,
        "writes": [],
        "charts": [],
        "highlights": [],
        "loop": {"lookups": 0, "cap": 4, "tools": [], "refused": []},
        "model_explanation": None,
    }


def _composite_sheet(prompt: str, message: str, rows: list[dict]) -> dict:
    from agent.sheets import _package, _sourced, _write, initial_state

    grid = [["Promotion", "Region", "Value"]]
    for row in rows:
        grid.append([row["promo"], row["region"], _sourced(row["value"], "promo performance | " + row["region"])])
    state = initial_state({})
    return _package(
        "promo_performance",
        "Promo comparison",
        [message],
        state,
        prompt,
        "Promo comparison",
        [_write("Promo comparison", grid, {"percent": ["C"]})],
        [],
        ["HB-3.7"],
    )
