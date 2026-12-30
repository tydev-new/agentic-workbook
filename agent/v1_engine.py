"""V1 AWS Context answering path.

AgentCore receives the question, short history, and team role. Denied
requests stop before any AWS Context call. AWS Context AgenticRetrieveStream
searches the context graph and may run a query. The Policy Checker then
matches recorded SQL to an approved template, reruns that template through
ExecuteSql, and picks official, exploratory, ask, stop, or denied. The
model never supplies an official number and never picks the outcome.
"""

from __future__ import annotations

import math
import os
from datetime import date


from agent.sheets import _sourced, _write, provenance
from agent.v1_context import (
    build_messages,
    extract_source_queries,
    get_client,
)
from agent.v1_policy import (
    catalog_by_id,
    compile_patterns,
    known_roles,
    load_policy,
    overlay_from_context,
)

from agent.v1_reading import ReadingError, exact_named_items, exact_named_metrics, parse_reading
from agent.v1_request import (
    detect_breakdown,
    detect_recommendation,
    detect_unofficial_column,
    detect_unsupported,
    requested_restricted,
    role_permissions,
    subject_names,
)
from agent.v1_scope import (
    apply_role_scope,
    is_catalog_lookup,
    question_out_of_scope,
    restricted_output_columns,
    role_scope,
    rows_within_scope,
    tables_from_sql,
)
from agent.v1_sql import bind_subject_sql, is_read_only

OUTCOME_BY_DECISION = {
    "ANSWER": "official",
    "EXPLORATORY": "exploratory",
    "ASK": "ask",
    "STOP": "stop",
    "DENIED": "denied",
}


def v1_enabled() -> bool:
    mode = os.environ.get("EXECUTION_MODE", "local").strip().lower() or "local"
    return mode in {"context", "aws_context"}


def _result(decision, reason, message, metric=None, label=None, extra=None) -> dict:
    payload = {
        "decision": decision,
        "outcome": OUTCOME_BY_DECISION[decision],
        "reason": reason,
        "metric": metric,
        "metric_label": label or metric or "",
        "message": message,
        "preview": None,
        "apply_enabled": False,
        "writes": [],
        "charts": [],
        "highlights": [],
        "metric_definition": None,
        "metric_source": None,
    }
    if extra:
        payload.update(extra)
    return payload


def _history_text(history) -> str:
    parts = []
    for turn in history or []:
        if isinstance(turn, dict) and str(turn.get("role") or "user").lower() == "user":
            parts.append(str(turn.get("content") or ""))
    return " ".join(parts).strip()


def _first_match(patterns: list[dict], text: str) -> dict | None:
    for item in patterns:
        if item["regex"].search(text or ""):
            return item
    return None


def _deny_before_retrieve(prompt: str, role: str, policy: dict, history=None) -> dict | None:
    denied = compile_patterns(policy.get("denied_patterns"))
    hit = _first_match(denied, prompt)
    if hit:
        return _result("DENIED", hit.get("reason") or "denied", hit.get("message") or "This request is denied.")
    if not role:
        return _result("DENIED", "denied", "Sign in required. No role was provided, so no data is returned.")
    if role not in known_roles(policy):
        return _result("DENIED", "denied", "Sign in required. This role is unknown, so no data is returned.")
    perms = role_permissions(policy, role)
    if not perms.get("official") and not perms.get("exploratory"):
        return _result("DENIED", "denied", f"Role '{role}' is not authorized.")
    if requested_restricted(prompt, policy, role):
        return _result("DENIED", "denied", f"Role '{role}' is not authorized for that data.")
    if question_out_of_scope(prompt, policy, role):
        return _result("DENIED", "denied", f"Role '{role}' is not authorized for that scope.")
    return None


def _load_catalog(client, policy: dict) -> dict:
    metrics = []
    queries = []
    try:
        metric_ids = " ".join((policy.get("metrics") or {}).keys())
        metrics = client.search(metric_ids or "metric", "AWS::CONTEXT::METRIC")
        queries = client.search("verified query template", "AWS::CONTEXT::VALID_SQL")
    except Exception:
        metrics = []
        queries = []
    return overlay_from_context(policy, metrics, queries)


def _as_float(value):
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _format_value(metric_spec: dict, value: float) -> str:
    kind = str(metric_spec.get("value_kind") or "number")
    if kind == "percent":
        return f"{value * 100:.2f}%"
    if kind == "currency":
        return "$" + format(value, ",.2f")
    return format(value, ",.4f").rstrip("0").rstrip(".")


def _coverage_ok(row: dict, spec: dict, subject: dict | None) -> bool:
    for rule in spec.get("coverage") or []:
        column = str(rule.get("column") or "")
        if not column:
            continue
        actual = _as_float(row.get(column))
        minimum = rule.get("min")
        source = str(rule.get("min_from") or "")
        if source.startswith("subject.") and subject is not None:
            minimum = subject.get(source.split(".", 1)[1])
        if minimum is None:
            continue
        if actual is None or actual < float(minimum):
            return False
    return True


def _required_ok(row: dict, spec: dict) -> bool:
    for column in spec.get("required_inputs") or []:
        if _as_float(row.get(column)) is None:
            return False
    for column in spec.get("positive_inputs") or []:
        value = _as_float(row.get(column))
        if value is None or value <= 0:
            return False
    return True


def _fresh(as_of: str, report_day: date, freshness_days: int) -> bool:
    try:
        data_day = date.fromisoformat(str(as_of)[:10])
    except ValueError:
        return False
    return (report_day - data_day).days <= freshness_days


def _reconcile(row: dict, ledger_row: dict | None, spec: dict, policy: dict) -> bool:
    recon = policy.get("reconciliation") or {}
    if not recon:
        return True
    if not ledger_row:
        return False
    column = str(spec.get("reconcile_column") or recon.get("compare_column") or "")
    left = _as_float(row.get(column))
    right = _as_float(ledger_row.get(str(recon.get("value_column") or "")))
    if left is None or right is None:
        return False
    left_r = round(left, 2)
    right_r = round(right, 2)
    denom = max(abs(left_r), abs(right_r))
    rel = 0.0 if denom == 0 else abs(left_r - right_r) / denom
    return rel <= float(policy.get("reconciliation_tolerance") or recon.get("tolerance") or 0)


def _reported_matches(rerun_rows: list[dict], reported_rows: list[dict], spec: dict, policy: dict) -> bool:
    if not reported_rows:
        return True
    key = str((policy.get("subjects") or {}).get("id_column") or "id")
    value_column = str(spec.get("value_column") or "")
    reported = {str(row.get(key)): row for row in reported_rows if row.get(key) is not None}
    if not reported:
        return True
    for row in rerun_rows:
        other = reported.get(str(row.get(key)))
        if not other or value_column not in other:
            continue
        left = _as_float(row.get(value_column))
        right = _as_float(other.get(value_column))
        if left is None or right is None:
            continue
        if abs(left - right) > 1e-4:
            return False
    return True


def _ledger_map(client, policy: dict, subject_ids: list[str]) -> dict[str, dict]:
    recon = policy.get("reconciliation") or {}
    sql = str(recon.get("sql") or "")
    if not sql:
        return {}
    tables = list(recon.get("tables") or [])
    ids = [item for item in subject_ids if item]
    if ids:
        in_list = ", ".join("'" + item.replace("'", "''") + "'" for item in ids)
        sql = sql.replace("<SUBJECT_IDS>", in_list)
    rows = client.execute_sql(sql, tables)
    key = str(recon.get("key_column") or (policy.get("subjects") or {}).get("id_column") or "id")
    return {str(row.get(key)): row for row in rows if row.get(key) is not None}


def _run_template(client, policy: dict, metric_id: str, subject_ids: list[str]) -> tuple[list[dict], str]:
    spec = (policy.get("templates") or {}).get(metric_id) or {}
    sql = bind_subject_sql(
        str(spec.get("sql") or ""),
        subject_ids,
        policy,
        [str(item.get("id") or "") for item in (policy.get("subjects") or {}).get("catalog") or []],
    )
    tables = list(spec.get("tables") or [])
    rows = client.execute_sql(sql, tables)
    return rows, sql


def _metric_text(policy: dict, metric_id: str) -> tuple[str, str, str]:
    spec = (policy.get("metrics") or {}).get(metric_id) or {}
    definition = str(spec.get("definition") or "")
    formula = str(spec.get("formula") or "")
    if formula and formula not in definition:
        definition = (definition + " Formula: " + formula).strip()
    source = str(spec.get("source") or "AWS Context metric catalog")
    return definition, source, str(spec.get("label") or metric_id)


def _official_answer(policy, metric_id, rows, sql, definition, source, request=None) -> dict:
    spec = policy["metrics"][metric_id]
    subjects = catalog_by_id(policy)
    key = str((policy.get("subjects") or {}).get("id_column") or "id")
    name_key = str((policy.get("subjects") or {}).get("name_column") or "name")
    value_column = str(spec.get("value_column") or metric_id)
    rules = list(spec.get("rules") or policy.get("rules") or [])
    table_name = str(spec.get("source_table") or "facts")
    sheet = str(spec.get("sheet") or spec.get("label") or metric_id)[:31]
    header = ["Subject", str(spec.get("label") or metric_id)]
    values = [header]
    bits = []
    first_value = None
    first_display = ""
    for row in rows:
        subject_id = str(row.get(key) or "")
        subject = subjects.get(subject_id) or {}
        name = str(row.get(name_key) or subject.get("name") or subject_id)
        number = float(row[value_column])
        display = _format_value(spec, number)
        if first_value is None:
            first_value = number
            first_display = display
        note = provenance(table_name, metric_id, name, rules, str(policy.get("as_of_utc") or ""))
        values.append([name, _sourced(round(number, 6), note)])
        bits.append(f"{name} ({display})")
    label = str(spec.get("label") or metric_id)
    request = request or {}
    operations = list(request.get("operations") or [])
    names = [bit.split(" (")[0] for bit in bits]
    derived = ""
    values_only = []
    for row in rows:
        values_only.append(float(row[value_column]))
    if "compare" in operations and len(values_only) >= 2:
        derived += " Compared values: " + ", ".join(_format_value(spec, item) for item in values_only) + "."
    if "difference" in operations and len(values_only) >= 2:
        pairs = []
        for left in range(len(values_only)):
            for right in range(left + 1, len(values_only)):
                pairs.append(
                    f"{names[left]} minus {names[right]}: {_format_value(spec, values_only[left] - values_only[right])}"
                )
        derived += " Difference: " + "; ".join(pairs) + "."
    if "ratio" in operations and len(values_only) == 2 and values_only[1] != 0:
        derived += f" Ratio: {values_only[0] / values_only[1]:.2f}."
    if "rank" in operations:
        derived += " Rank: " + ", ".join(names) + "."
    corrected = str((request.get("subjects") or {}).get("corrected") or "")
    corrected_name = ""
    if corrected:
        corrected_name = str((subjects.get(corrected) or {}).get("name") or corrected)
    calculation = str(request.get("calculation") or ", ".join(operations) or "single")
    excluded_names = list(request.get("excluded_names") or [])
    period = str(request.get("period") or policy.get("default_period") or "default")
    if operations and (len(rows) > 1 or "rank" in operations or calculation != "single"):
        message = f"Computed {calculation} of {label} for " + ", ".join(names) + "." + derived
        if bits:
            message += " Results: " + ", ".join(bits) + "."
    elif len(rows) == 1:
        message = f"{bits[0].split(' (')[0]} {label} is {first_display}."
    else:
        message = f"{label}: " + ", ".join(bits) + "."
    message = (
        f"Metric {label}. Items: " + ", ".join(names)
        + ". Excluded: " + (", ".join(excluded_names) if excluded_names else "none")
        + f". Operation: {calculation}. Period: {period}. "
        + message
    )
    if corrected_name:
        message = f"Using {corrected_name}. " + message
    if definition:
        message += f" Definition ({source}): {definition}"
    preview = {
        "value": first_value,
        "display": first_display,
        "metric": metric_id,
        "sheet": sheet,
        "metric_definition": definition,
        "metric_source": source,
    }
    return {
        "decision": "ANSWER",
        "outcome": "official",
        "reason": "verified",
        "metric": metric_id,
        "metric_label": label,
        "message": message,
        "preview": preview,
        "apply_enabled": True,
        "writes": [_write(sheet, values, {})],
        "charts": [],
        "highlights": [message],
        "handbook_rules": rules,
        "metric_definition": definition,
        "metric_source": source,
        "sql": sql,
        "intent": metric_id,
        "title": label,
    }


def _exploratory(policy, prompt, answer_text, sql, metric, role="", rows=None, queries=None) -> dict:
    if role_scope(policy, role):
        ok, why = rows_within_scope(rows or [], policy, role)
        if not ok:
            return _result("DENIED", "denied", why or f"Role '{role}' is not authorized for that scope.")
        blocked = restricted_output_columns(sql, policy, role)
        if blocked:
            return _result("DENIED", "denied", f"Role '{role}' is not authorized for that column.")
    limit = int(((policy.get("exploratory") or {}).get("row_limit") or 20))
    assumed = str((policy.get("exploratory") or {}).get("assumed_definition") or "Not in the rulebook yet.")
    safe_sql = sql if is_read_only(sql) else ""
    if safe_sql and "limit" not in safe_sql.lower():
        safe_sql = safe_sql.rstrip("; ") + f" LIMIT {limit}"
    del answer_text
    message = "Unofficial exploratory result. Not in the rulebook yet. " + assumed
    return _result(
        "EXPLORATORY",
        "not_in_rulebook",
        message,
        metric,
        extra={
            "exploratory": {
                "label": "not in the rulebook yet",
                "assumed_definition": assumed,
                "sql": safe_sql,
                "row_limit": limit,
                "rows": list(rows or []),
            }
        },
    )


def handle_v1_request(payload: dict, client=None) -> dict:
    """Run the V1 path. Tests pass a stub client and never call AWS."""
    body = payload if isinstance(payload, dict) else {}
    prompt = str(body.get("prompt") or body.get("input") or "").strip()
    history = body.get("history") or []
    role = str(body.get("role") or "").strip().lower()
    policy = load_policy()
    denied = _deny_before_retrieve(prompt, role, policy, history)
    if denied:
        denied["agent_called"] = False
        return denied

    runtime = client or get_client()
    policy = _load_catalog(runtime, policy)

    retrieve = runtime.retrieve(build_messages(prompt, history))
    answer_text = str((retrieve or {}).get("answer") or "")
    source_queries = extract_source_queries(retrieve)
    lowered = answer_text.lower()
    missing_phrases = [str(item).lower() for item in policy.get("missing_answer_phrases") or []]
    unavailable_phrases = [str(item).lower() for item in policy.get("unavailable_phrases") or ["unavailable", "not available", "cannot access", "no authorized"]]

    blocked = _block_from_phrases(prompt, policy)
    if blocked:
        if blocked["decision"] == "EXPLORATORY":
            return _rerun_exploratory(runtime, policy, prompt, answer_text, source_queries, blocked.get("metric"), role)
        return blocked

    try:
        reading = parse_reading(answer_text, policy)
    except ReadingError:
        if any(phrase in lowered for phrase in missing_phrases + unavailable_phrases):
            return _result("STOP", "missing_data", "The requested data is missing. No estimate is used.")
        return _result("ASK", "missing_reading", "The reading block is missing or not valid. No official answer is used.")

    if reading.get("used_all") and not reading.get("items_included"):
        return _result("STOP", "missing_data", "Every catalog item was excluded. No official answer is used.")
    if not reading.get("used_all") and set(reading.get("included_raw") or []) & set(reading.get("items_excluded") or []):
        return _result("ASK", "ambiguous", "An item cannot be both included and excluded.")
    if not reading.get("items_included") and reading.get("metrics"):
        return _result("ASK", "ambiguous", str(policy.get("ambiguous_subject_message") or "Which catalog item should I use?"))

    if reading.get("ambiguous"):
        return _result("ASK", "ambiguous", "The question is unclear. Please clarify the item, metric, or period.")
    if reading.get("advice_requested"):
        return _result("STOP", "recommendation", "A recommendation is not an official answer.")
    if reading.get("unanswered"):
        return _result("STOP", "missing_data", "Part of the question cannot be answered. No estimate is used.")
    if reading.get("followup") == "unclear":
        return _result("ASK", "ambiguous", "The follow-up is unclear. Please restate the item and metric.")

    subjects = list(reading.get("items_included") or [])
    excluded = list(reading.get("items_excluded") or [])
    named = exact_named_items(prompt, policy)
    if named and reading.get("followup") != "add" and not reading.get("used_all"):
        extra = [item for item in subjects if item not in named]
        omitted = [item for item in named if item not in subjects and item not in set(excluded)]
        if extra or omitted:
            return _result("ASK", "reading_conflict", "The reading does not match the items named in the latest message.")
    follow_block = _followup_block(prompt, history, policy, reading)
    if follow_block:
        return follow_block
    carried = _carried_restriction(prompt, history, policy, role, reading)
    if carried:
        return carried

    metrics = list(reading.get("metrics") or [])
    if not metrics:
        return _lower_or_stop(runtime, policy, prompt, answer_text, source_queries, role, reading)

    period_block = _period_block(reading, policy, metrics)
    if period_block:
        return period_block

    filters = _parse_filters(reading.get("filters") or "", policy)
    if filters is None:
        return _result("STOP", "unsupported_metric", "A filter could not be read. No official answer is used.")
    if _filters_out_of_scope(filters, policy, role) or _reading_scope_denied(reading, policy, role):
        return _result("DENIED", "denied", f"Role '{role}' is not authorized for that scope.")
    if filters:
        return _filter_outcome(runtime, policy, prompt, source_queries, role, filters)

    operations = list(reading.get("operations") or [])
    breakdown_id = str(reading.get("breakdown") or "")
    mentioned = _question_breakdown(prompt, policy)
    if mentioned and not breakdown_id:
        return _result("ASK", "reading_conflict", "The question asks for a breakdown the reading does not declare.")
    if breakdown_id and not mentioned and "breakdown" not in operations:
        return _result("ASK", "reading_conflict", "The reading names a breakdown the latest message did not ask for.")
    if "breakdown" in operations or breakdown_id:
        dimension = next((item for item in policy.get("dimensions") or [] if str(item.get("id")) == breakdown_id), None)
        if not dimension:
            return _result("STOP", "unsupported_metric", "That breakdown dimension is not defined. No total is substituted.")
        return _breakdown_outcome(runtime, policy, prompt, answer_text, source_queries, role, dimension)

    combo = _operation_block(operations, subjects, reading.get("rank_order") or "none")
    if combo:
        return combo

    perms = role_permissions(policy, role)
    allowed_metrics = {str(item) for item in perms.get("metrics") or []}
    for metric_id in metrics:
        if not perms.get("official") or (allowed_metrics and metric_id not in allowed_metrics):
            return _result("DENIED", "denied", f"Role '{role}' is not authorized for official reports.", metric_id)
        if metric_id not in (policy.get("templates") or {}):
            return _result("STOP", "unsupported_metric", "An official metric needs a verified query template.", metric_id)

    built = []
    for metric_id in metrics:
        outcome = _official_metric(runtime, policy, role, metric_id, subjects, excluded, source_queries, operations, reading)
        if outcome.get("decision") != "ANSWER":
            return outcome
        built.append(outcome)
    if len(built) == 1:
        return built[0]
    return _combine_official(built)


def _block_from_phrases(prompt: str, policy: dict) -> dict | None:
    stop_hit = _first_match(compile_patterns(policy.get("stop_patterns")), prompt)
    if stop_hit:
        return _result("STOP", stop_hit.get("reason") or "missing_data", stop_hit.get("message") or "No estimate is used.")
    unsupported = detect_unsupported(prompt, policy)
    if unsupported:
        outcome = str(unsupported.get("outcome") or "stop")
        decision = {"stop": "STOP", "ask": "ASK", "exploratory": "EXPLORATORY", "denied": "DENIED"}.get(outcome, "STOP")
        payload = _result(decision, unsupported.get("reason") or "unsupported_metric", unsupported.get("message") or "That request is not an official report.")
        payload["metric"] = unsupported.get("metric")
        return payload
    recommendation = detect_recommendation(prompt, policy)
    if recommendation:
        labels = [str((policy.get("metrics") or {}).get(metric_id, {}).get("label") or metric_id) for metric_id in (policy.get("metrics") or {})]
        message = str(recommendation.get("message") or "That asks for a recommendation.")
        if labels:
            message += " Official metrics that can be answered: " + ", ".join(labels) + "."
        return _result("STOP", "recommendation", message)
    ask_hit = _first_match(compile_patterns(policy.get("ask_patterns")), prompt)
    if ask_hit:
        return _result("ASK", ask_hit.get("reason") or "ambiguous", ask_hit.get("message") or "Please clarify the question.")
    return None


def _rerun_exploratory(runtime, policy, prompt, answer_text, source_queries, metric, role) -> dict:
    perms = role_permissions(policy, role)
    if not perms.get("exploratory"):
        return _result("DENIED", "denied", f"Role '{role}' is not authorized.")
    sql = next((item["sql"] for item in source_queries if item.get("sql") and not is_catalog_lookup(item["sql"], policy)), "")
    if not sql:
        sql = next((item["sql"] for item in source_queries if item.get("sql")), "")
    sql = apply_role_scope(sql, policy, role)
    rows = []
    tables = tables_from_sql(sql)
    if sql and runtime is not None:
        try:
            rows = runtime.execute_sql(sql, tables)
        except Exception:
            rows = []
    if role_scope(policy, role):
        ok, why = rows_within_scope(rows, policy, role)
        if not ok:
            return _result("DENIED", "denied", why or f"Role '{role}' is not authorized for that scope.")
        blocked = restricted_output_columns(sql, policy, role)
        if blocked:
            return _result("DENIED", "denied", f"Role '{role}' is not authorized for that column.")
    return _exploratory(policy, prompt, "", sql, metric, role, rows, source_queries)


def _lower_unofficial(runtime, policy, prompt, answer_text, source_queries, role, unofficial) -> dict:
    perms = role_permissions(policy, role)
    if not perms.get("exploratory"):
        return _result("DENIED", "denied", f"Role '{role}' is not authorized.")
    return _rerun_exploratory(runtime, policy, prompt, answer_text, source_queries, unofficial, role)


def _breakdown_outcome(runtime, policy, prompt, answer_text, source_queries, role, breakdown) -> dict:
    breakdown = breakdown or {}
    official = bool(breakdown.get("official"))
    official_roles = {str(item).strip().lower() for item in breakdown.get("official_roles") or []}
    exploratory_roles = {str(item).strip().lower() for item in breakdown.get("exploratory_roles") or []}
    if official and role in official_roles:
        return _result("STOP", "unsupported_metric", "An official breakdown needs a verified query template. No total is substituted.")
    if exploratory_roles and role not in exploratory_roles and role not in official_roles:
        return _result("DENIED", "denied", f"Role '{role}' is not authorized for that breakdown.")
    if role in exploratory_roles or (not exploratory_roles and role_permissions(policy, role).get("exploratory")):
        return _rerun_exploratory(runtime, policy, prompt, answer_text, source_queries, breakdown.get("id"), role)
    return _result("DENIED", "denied", f"Role '{role}' is not authorized for that breakdown.")


def _parse_filters(text: str, policy: dict):
    raw = (text or "").strip()
    if not raw or raw.lower() == "none":
        return []
    known = set(scope_columns(policy))
    known.update(str(item.get("id") or "") for item in policy.get("dimensions") or [])
    parsed = []
    for part in raw.split(","):
        if "=" not in part:
            return None
        dimension, value = part.split("=", 1)
        dimension = dimension.strip()
        value = value.strip().strip("'\"")
        if not dimension or not value or dimension not in known:
            return None
        parsed.append((dimension, value))
    return parsed


def scope_columns(policy: dict) -> set[str]:
    return {str(key) for key in (policy.get("scope_columns") or {})}


def _filters_out_of_scope(filters, policy, role) -> bool:
    allowed = role_scope(policy, role)
    if not allowed:
        return False
    for dimension, value in filters or []:
        permitted = {item.lower() for item in allowed.get(dimension) or []}
        if permitted and value.lower() not in permitted:
            return True
    return False


def _reading_scope_denied(reading, policy, role) -> bool:
    blob = " ".join(
        [
            str(reading.get("filters") or ""),
            str(reading.get("period") or ""),
            str(reading.get("breakdown") or ""),
        ]
    )
    return question_out_of_scope(blob, policy, role)


def _period_block(reading, policy, metrics) -> dict | None:
    period = str(reading.get("period") or "").strip().lower()
    default = str(policy.get("default_period") or "default").strip().lower()
    for metric_id in metrics:
        spec = (policy.get("metrics") or {}).get(metric_id) or {}
        allowed = {str(item).strip().lower() for item in spec.get("default_periods") or [default]}
        allowed.add(default)
        if period not in allowed:
            outcome = str(spec.get("period_mismatch") or "stop")
            decision = "ASK" if outcome == "ask" else "STOP"
            return _result(decision, "missing_data", "That period is not the approved period for this metric.", metric_id)
    return None


def _operation_block(operations, subjects, rank_order) -> dict | None:
    count = len(subjects)
    if "single" in operations and count != 1:
        return _result("ASK", "ambiguous", "A single result needs one item.")
    if "compare" in operations and count < 2:
        return _result("ASK", "ambiguous", "A comparison needs at least two items.")
    if "difference" in operations and count < 2:
        return _result("ASK", "ambiguous", "A difference needs at least two items.")
    if "ratio" in operations and count != 2:
        return _result("ASK", "ambiguous", "A ratio needs exactly two items.")
    if "rank" in operations and (count < 2 or rank_order not in {"high_to_low", "low_to_high"}):
        return _result("ASK", "ambiguous", "A rank needs at least two items and a rank order.")
    if "single" in operations and any(item in operations for item in ("compare", "difference", "ratio", "rank")):
        return _result("ASK", "ambiguous", "Those operations cannot be combined with a single result.")
    return None


def _followup_block(prompt, history, policy, reading) -> dict | None:
    if not history:
        return None
    latest_items = exact_named_items(prompt, policy)
    latest_metrics = exact_named_metrics(prompt, policy)
    history_text = _history_text(history)
    earlier_items = exact_named_items(history_text, policy)
    earlier_metrics = exact_named_metrics(history_text, policy)
    included = list(reading.get("items_included") or [])
    metrics = list(reading.get("metrics") or [])
    followup = reading.get("followup")
    if followup == "replace":
        if any(item in earlier_items and item not in latest_items for item in included):
            return _result("ASK", "followup", "The follow-up replaced the item. Please confirm the item to use.")
        if any(metric in earlier_metrics and metric not in latest_metrics for metric in metrics):
            return _result("ASK", "followup", "The follow-up replaced the metric. Please confirm the metric to use.")
    if latest_items and followup != "add":
        extra = [item for item in included if item not in latest_items and not reading.get("used_all")]
        if extra:
            return _result("ASK", "followup", "The reading includes an earlier item the latest message does not name.")
    if len(metrics) > 1 and followup not in {"add", "keep"}:
        return _result("ASK", "followup", "Please confirm whether those metrics were requested together.")
    if latest_items:
        omitted = [item for item in latest_items if item not in included and item not in set(reading.get("items_excluded") or [])]
        if omitted and followup != "replace":
            return _result("ASK", "reading_conflict", "The reading does not match the items named in the latest message.")
    return None


def _filter_outcome(runtime, policy, prompt, source_queries, role, filters) -> dict:
    supported = {str(item) for item in policy.get("supported_filters") or []}
    if filters and all(dimension in supported for dimension, _value in filters):
        return _result("STOP", "unsupported_metric", "The approved template cannot apply that filter.")
    dimension = next((item for item in policy.get("dimensions") or [] if str(item.get("id")) == filters[0][0]), None)
    if not dimension:
        return _result("STOP", "unsupported_metric", "That filter is not supported by an approved template.")
    return _breakdown_outcome(runtime, policy, prompt, "", source_queries, role, dimension)


def _question_breakdown(prompt: str, policy: dict) -> str:
    """Return a dimension id only to detect a mismatch with the reading."""
    found = detect_breakdown(prompt, policy)
    if not found:
        return ""
    dimension_id = str(found.get("id") or "")
    if dimension_id == "breakdown":
        return "breakdown"
    return dimension_id


def _carried_restriction(prompt, history, policy, role, reading) -> dict | None:
    if not history or reading.get("followup") not in {"keep", "add"}:
        return None
    perms = role_permissions(policy, role)
    allowed = {str(item) for item in perms.get("metrics") or []}
    for metric_id in reading.get("metrics") or []:
        spec = (policy.get("metrics") or {}).get(metric_id) or {}
        if allowed and metric_id not in allowed:
            return _result("DENIED", "denied", f"Role '{role}' is not authorized for that data.")
        if spec.get("restricted") and metric_id not in allowed:
            return _result("DENIED", "denied", f"Role '{role}' is not authorized for that data.")
    if _reading_scope_denied(reading, policy, role):
        return _result("DENIED", "denied", f"Role '{role}' is not authorized for that scope.")
    return None


def _lower_or_stop(runtime, policy, prompt, answer_text, source_queries, role, reading) -> dict:
    mentioned = _question_breakdown(prompt, policy)
    breakdown_id = str(reading.get("breakdown") or "")
    if mentioned and not breakdown_id:
        return _result("ASK", "reading_conflict", "The question asks for a breakdown the reading does not declare.")
    if breakdown_id or "breakdown" in (reading.get("operations") or []):
        dimension = next((item for item in policy.get("dimensions") or [] if str(item.get("id")) == breakdown_id), None)
        if not dimension:
            return _result("STOP", "unsupported_metric", "That breakdown dimension is not defined. No total is substituted.")
        return _breakdown_outcome(runtime, policy, prompt, answer_text, source_queries, role, dimension)
    unofficial = detect_unofficial_column(prompt, policy)
    if unofficial:
        return _rerun_exploratory(runtime, policy, prompt, answer_text, source_queries, unofficial, role)
    return _result("ASK", "ambiguous", "Please name one official metric.")


def _official_metric(runtime, policy, role, metric_id, subjects, excluded, source_queries, operations, reading) -> dict:
    try:
        rows, sql = _run_template(runtime, policy, metric_id, subjects)
        ledger = _ledger_map(runtime, policy, subjects)
    except Exception:
        return _result("STOP", "source_unavailable", "The approved query could not be rerun. No estimate is used.", metric_id)

    spec = policy["metrics"][metric_id]
    key = str((policy.get("subjects") or {}).get("id_column") or "id")
    wanted = list(subjects)
    counts = {}
    for row in rows:
        subject_id = str(row.get(key) or "")
        counts[subject_id] = counts.get(subject_id, 0) + 1
    if set(counts) - set(wanted) or any(counts.get(item, 0) != 1 for item in wanted):
        return _result("STOP", "missing_data", "The approved query did not return exactly one row for every requested item.", metric_id)
    rows = [row for row in rows if str(row.get(key) or "") in set(wanted)]
    if role_scope(policy, role):
        ok, why = rows_within_scope(rows, policy, role)
        if not ok:
            return _result("DENIED", "denied", why or f"Role '{role}' is not authorized for that scope.", metric_id)

    report_day = date.fromisoformat(str(policy.get("as_of_utc") or "1970-01-01")[:10])
    freshness_days = int(policy.get("freshness_days") or 0)
    catalog = catalog_by_id(policy)
    recon = policy.get("reconciliation") or {}
    as_of_column = str(recon.get("as_of_column") or "")
    for row in rows:
        subject_id = str(row.get(key) or "")
        subject = catalog.get(subject_id)
        if not _required_ok(row, spec):
            return _result("STOP", "missing_data", "A required input is missing. No estimate is used.", metric_id)
        if not _coverage_ok(row, spec, subject):
            return _result("STOP", "missing_data", "Date coverage is incomplete. No estimate is used.", metric_id)
        ledger_row = ledger.get(subject_id) if recon else None
        if recon:
            if not ledger_row:
                return _result("STOP", "source_unavailable", "The reconciliation source is missing. No estimate is used.", metric_id)
            if as_of_column and not _fresh(str(ledger_row.get(as_of_column) or ""), report_day, freshness_days):
                return _result("STOP", "source_unavailable", "The source is stale. No estimate is used.", metric_id)
            if not _reconcile(row, ledger_row, spec, policy):
                return _result("STOP", "reconciliation_failed", "The sources do not reconcile. No estimate is used.", metric_id)
        if _as_float(row.get(str(spec.get("value_column") or metric_id))) is None:
            return _result("STOP", "missing_data", "The approved query did not return the metric value.", metric_id)

    value_column = str(spec.get("value_column") or metric_id)
    values = [_as_float(row.get(value_column)) for row in rows]
    if "ratio" in operations and (len(values) != 2 or values[1] in (None, 0)):
        return _result("ASK", "ambiguous", "A ratio needs a nonzero second value.", metric_id)
    rank_order = str(reading.get("rank_order") or "none")
    if "rank" in operations:
        rows = sorted(rows, key=lambda row: float(row[value_column]), reverse=(rank_order == "high_to_low"))
    definition, source, _label = _metric_text(policy, metric_id)
    request = {
        "operations": list(operations),
        "calculation": ", ".join(operations),
        "subjects": {"ids": subjects},
        "excluded_names": subject_names(policy, excluded),
        "period": reading.get("period") or policy.get("default_period") or "default",
    }
    answer = _official_answer(policy, metric_id, rows, sql, definition, source, request)
    if "rank" in operations:
        answer["rank_order"] = rank_order
        answer["message"] += f" Rank order: {rank_order}."
    answer["message"] += f" Query template: {metric_id}."
    if "difference" in operations and "Difference:" not in answer["message"]:
        return _result("STOP", "coverage_mismatch", "The difference could not be rendered.", metric_id)
    if "ratio" in operations and "Ratio:" not in answer["message"]:
        return _result("STOP", "coverage_mismatch", "The ratio could not be rendered.", metric_id)
    answer["reading"] = {
        "items_included": subjects,
        "items_excluded": excluded,
        "metrics": list(reading.get("metrics") or []),
        "operations": list(operations),
        "rank_order": rank_order,
        "breakdown": reading.get("breakdown") or "",
        "period": reading.get("period"),
        "followup": reading.get("followup"),
    }
    return answer


def _combine_official(parts: list[dict]) -> dict:
    first = dict(parts[0])
    first["message"] = " ".join(part.get("message") or "" for part in parts)
    first["writes"] = []
    for part in parts:
        first["writes"].extend(part.get("writes") or [])
    first["results"] = [
        {
            "metric": part.get("metric"),
            "definition": part.get("metric_definition"),
            "source": part.get("metric_source"),
            "sql": part.get("sql"),
            "preview": part.get("preview"),
        }
        for part in parts
    ]
    first["sql"] = parts[0].get("sql")
    return first
