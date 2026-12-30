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
    metric_from_citations,
)
from agent.v1_policy import (
    catalog_by_id,
    compile_patterns,
    known_roles,
    load_policy,
    overlay_from_context,
)
from agent.v1_request import (
    requested_restricted,
    role_permissions,
    subject_names,
    understand,
)
from agent.v1_scope import (
    prove_result_scope,
    question_out_of_scope,
    restricted_output_columns,
    role_scope,
)
from agent.v1_sql import bind_subject_sql, is_read_only, match_template, parse_rows_text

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
    history_text = _history_text(history)
    if requested_restricted(prompt, policy, role) or (history_text and requested_restricted(history_text, policy, role) and not prompt):
        return _result("DENIED", "denied", f"Role '{role}' is not authorized for that data.")
    if requested_restricted(prompt, policy, role):
        return _result("DENIED", "denied", f"Role '{role}' is not authorized for that data.")
    history_blob = _history_text(history)
    if question_out_of_scope(prompt, policy, role) or question_out_of_scope(history_blob, policy, role):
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
    if ("difference" in operations or "compare" in operations) and len(values_only) >= 2:
        derived = f" Difference: {_format_value(spec, values_only[0] - values_only[1])}."
    elif "ratio" in operations and len(values_only) >= 2 and values_only[1] != 0:
        derived = f" Ratio: {values_only[0] / values_only[1]:.2f}."
    corrected = str((request.get("subjects") or {}).get("corrected") or "")
    corrected_name = ""
    if corrected:
        corrected_name = str((subjects.get(corrected) or {}).get("name") or corrected)
    if operations and (len(rows) > 1 or "exclude" in operations or "rank" in operations):
        op_label = "compare" if "compare" in operations else operations[0]
        message = f"Computed {op_label} of {label} for " + ", ".join(names) + "." + derived
        if bits:
            message += " Results: " + ", ".join(bits) + "."
    elif len(rows) == 1:
        message = f"{bits[0].split(' (')[0]} {label} is {first_display}."
    else:
        message = f"{label}: " + ", ".join(bits) + "."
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


def _exploratory(policy, prompt, answer_text, sql, metric, role="", rows=None) -> dict:
    if role_scope(policy, role):
        ok, why = prove_result_scope(sql, rows or [], policy, role)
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
    message = "Not in the rulebook yet. " + (answer_text[:400] if answer_text else assumed)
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
    request = understand(prompt, history, policy)

    retrieve = runtime.retrieve(build_messages(prompt, history))
    answer_text = str((retrieve or {}).get("answer") or "")
    source_queries = extract_source_queries(retrieve)
    lowered = answer_text.lower()
    missing_phrases = [str(item).lower() for item in policy.get("missing_answer_phrases") or []]
    unavailable_phrases = [str(item).lower() for item in policy.get("unavailable_phrases") or ["unavailable", "not available", "cannot access", "no authorized"]]

    stop_hit = _first_match(compile_patterns(policy.get("stop_patterns")), prompt)
    if stop_hit:
        return _result("STOP", stop_hit.get("reason") or "missing_data", stop_hit.get("message") or "No estimate is used.")

    if request.get("unsupported"):
        unsupported = request["unsupported"]
        outcome = str(unsupported.get("outcome") or "stop")
        decision = {"stop": "STOP", "ask": "ASK", "exploratory": "EXPLORATORY", "denied": "DENIED"}.get(outcome, "STOP")
        if decision == "EXPLORATORY":
            sql = next((item["sql"] for item in source_queries if item.get("sql")), "")
            return _exploratory(policy, prompt, answer_text, sql, unsupported.get("metric"), role)
        return _result(decision, unsupported.get("reason") or "unsupported_metric", unsupported.get("message") or "That request is not an official report.")

    if request.get("recommendation"):
        labels = [str((policy.get("metrics") or {}).get(metric_id, {}).get("label") or metric_id) for metric_id in (policy.get("metrics") or {})]
        message = str((request.get("recommendation") or {}).get("message") or "That asks for a recommendation.")
        if labels:
            message += " Official metrics that can be answered: " + ", ".join(labels) + "."
        return _result("ASK", "recommendation", message)

    breakdown = request.get("breakdown")
    if breakdown:
        official = bool(breakdown.get("official"))
        official_roles = {str(item).strip().lower() for item in breakdown.get("official_roles") or policy.get("allowed_roles") or []}
        exploratory_roles = {str(item).strip().lower() for item in breakdown.get("exploratory_roles") or []}
        if official and role in official_roles and (breakdown.get("sql") or breakdown.get("template_sql")):
            pass
        elif official and role in official_roles:
            return _result("STOP", "unsupported_metric", "An official breakdown needs a verified query template. No total is substituted.")
        elif role in exploratory_roles or (not exploratory_roles and role_permissions(policy, role).get("exploratory")):
            if exploratory_roles and role not in exploratory_roles:
                return _result("DENIED", "denied", f"Role '{role}' is not authorized for that breakdown.")
            sql = next((item["sql"] for item in source_queries if item.get("sql")), "")
            rows = []
            if sql and runtime is not None:
                try:
                    rows = runtime.execute_sql(sql, [])
                except Exception:
                    rows = []
            return _exploratory(policy, prompt, answer_text, sql, breakdown.get("id"), role, rows)
        else:
            return _result("DENIED", "denied", f"Role '{role}' is not authorized for that breakdown.")

    exploratory_hit = request.get("exploratory")
    if exploratory_hit or (request.get("unofficial_column") and not request.get("metrics")):
        perms = role_permissions(policy, role)
        if not perms.get("exploratory"):
            return _result("DENIED", "denied", f"Role '{role}' is not authorized.")
        sql = next((item["sql"] for item in source_queries if item.get("sql")), "")
        rows = []
        if sql:
            try:
                rows = runtime.execute_sql(sql, [])
            except Exception:
                rows = []
        metric = (exploratory_hit or {}).get("metric") or request.get("unofficial_column")
        return _exploratory(policy, prompt, answer_text, sql, metric, role, rows)

    ask_hit = _first_match(compile_patterns(policy.get("ask_patterns")), prompt)
    if ask_hit:
        return _result("ASK", ask_hit.get("reason") or "ambiguous", ask_hit.get("message") or "Please clarify the question.")

    if any(phrase in lowered for phrase in missing_phrases + unavailable_phrases):
        return _result("STOP", "missing_data", answer_text[:400] or "The requested data is missing.")
    if not source_queries:
        return _result("STOP", "source_unavailable", "AWS Context recorded no query. No official number is used.")

    templates = policy.get("templates") or {}
    matched = []
    unapproved = []
    for item in source_queries:
        template_id = match_template(item["sql"], templates, policy)
        if template_id:
            matched.append((template_id, item))
        elif is_read_only(item["sql"]):
            unapproved.append(item)

    prompt_metrics = list(request.get("metrics") or [])
    if len(prompt_metrics) > 1:
        return _result("ASK", "one_metric", str(policy.get("one_metric_message") or "Please choose one metric at a time."))

    subject_info = request.get("subjects") or {}
    subjects = list(subject_info.get("ids") or [])
    subject_status = str(subject_info.get("status") or "")
    if subject_status in {"ambiguous", "partial"}:
        names = subject_names(policy, subjects) if subjects else []
        hint = f" Did you mean {names[0]}?" if len(names) == 1 else ""
        return _result("ASK", "ambiguous", str(policy.get("ambiguous_subject_message") or "Which catalog item should I use?") + hint)

    chosen_metric = prompt_metrics[0] if len(prompt_metrics) == 1 else None
    reported_rows = None
    used_approved = False
    if matched and not unapproved:
        distinct = list({item[0] for item in matched})
        if len(distinct) != 1:
            return _result("ASK", "one_metric", str(policy.get("one_metric_message") or "Please choose one metric at a time."))
        if chosen_metric and distinct[0] != chosen_metric and not request.get("prompt_metrics"):
            return _result("STOP", "unsupported_metric", "The recorded query does not cover the metric that was asked.")
        chosen_metric = chosen_metric or distinct[0]
        used_approved = True
        reported_rows = parse_rows_text(matched[-1][1].get("rows_text") or "")
    elif not chosen_metric:
        cited_def, cited_src, cited_metric = metric_from_citations(retrieve, policy)
        del cited_def, cited_src
        chosen_metric = cited_metric

    if not chosen_metric or chosen_metric not in (policy.get("metrics") or {}):
        ask_phrases = [str(item).lower() for item in policy.get("ask_answer_phrases") or []]
        if any(phrase in lowered for phrase in ask_phrases):
            return _result("ASK", "ambiguous", answer_text[:400] or "Please clarify the question.")
        if unapproved:
            return _result("STOP", "query_not_approved", "The recorded SQL does not match an approved verified query template.")
        return _result("ASK", "ambiguous", answer_text[:300] or "Please name one official metric and one catalog item.")

    if not subjects:
        return _result("ASK", "ambiguous", str(policy.get("ambiguous_subject_message") or "Which catalog item should I use?"), chosen_metric)

    perms = role_permissions(policy, role)
    allowed_metrics = {str(item) for item in perms.get("metrics") or []}
    if not perms.get("official") or (allowed_metrics and chosen_metric not in allowed_metrics):
        return _result("DENIED", "denied", f"Role '{role}' is not authorized for official reports.", chosen_metric)

    try:
        rows, sql = _run_template(runtime, policy, chosen_metric, subjects)
        ledger = _ledger_map(runtime, policy, [str(row.get((policy.get("subjects") or {}).get("id_column") or "id")) for row in rows] or subjects)
    except Exception:
        return _result("STOP", "source_unavailable", "The approved query could not be rerun. No estimate is used.", chosen_metric)

    spec = policy["metrics"][chosen_metric]
    key = str((policy.get("subjects") or {}).get("id_column") or "id")
    wanted = set(subjects)
    rows = [row for row in rows if str(row.get(key) or "") in wanted]
    if not rows:
        return _result("STOP", "missing_data", "The approved query returned no rows. No estimate is used.", chosen_metric)
    missing_ids = [item for item in subjects if item not in {str(row.get(key) or "") for row in rows}]
    if missing_ids:
        return _result("STOP", "missing_data", "The approved query did not cover every requested item. No estimate is used.", chosen_metric)

    report_day = date.fromisoformat(str(policy.get("as_of_utc") or "1970-01-01")[:10])
    freshness_days = int(policy.get("freshness_days") or 0)
    catalog = catalog_by_id(policy)
    key = str((policy.get("subjects") or {}).get("id_column") or "id")
    recon = policy.get("reconciliation") or {}
    as_of_column = str(recon.get("as_of_column") or "")

    if used_approved and not _reported_matches(rows, reported_rows or [], spec, policy):
        # The agent number is ignored. The rerun is the official value.
        pass

    for row in rows:
        subject_id = str(row.get(key) or "")
        subject = catalog.get(subject_id)
        if not _required_ok(row, spec):
            return _result("STOP", "missing_data", "A required input is missing. No estimate is used.", chosen_metric)
        if not _coverage_ok(row, spec, subject):
            return _result("STOP", "missing_data", "Date coverage is incomplete. No estimate is used.", chosen_metric)
        ledger_row = ledger.get(subject_id) if recon else None
        if recon:
            if not ledger_row:
                return _result("STOP", "source_unavailable", "The reconciliation source is missing. No estimate is used.", chosen_metric)
            if as_of_column and not _fresh(str(ledger_row.get(as_of_column) or ""), report_day, freshness_days):
                return _result("STOP", "source_unavailable", "The source is stale. No estimate is used.", chosen_metric)
            if not _reconcile(row, ledger_row, spec, policy):
                return _result("STOP", "reconciliation_failed", "The sources do not reconcile. No estimate is used.", chosen_metric)
        value = _as_float(row.get(str(spec.get("value_column") or chosen_metric)))
        if value is None:
            return _result("STOP", "missing_data", "The approved query did not return the metric value.", chosen_metric)

    definition, source, _cited = metric_from_citations(retrieve, policy)
    if not definition:
        definition = str(spec.get("definition") or "")
        source = str(spec.get("source") or "AWS Context metric catalog")
    if "rank" in (request.get("operations") or []):
        rows = sorted(rows, key=lambda row: float(row[str(spec.get("value_column") or chosen_metric)]), reverse=True)
    returned = {str(row.get(key) or "") for row in rows}
    if returned - wanted or wanted - returned:
        return _result("STOP", "missing_data", "The reply does not cover exactly the requested items. No estimate is used.", chosen_metric)
    if request.get("breakdown"):
        return _result("STOP", "unsupported_metric", "A breakdown was requested. The overall total is not an official answer.", chosen_metric)
    return _official_answer(policy, chosen_metric, rows, sql, definition, source, request)
