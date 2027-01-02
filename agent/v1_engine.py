"""V1 AWS Context answering path.

AgentCore receives the question, short history, and team role. Denied
requests stop before any AWS Context call. AWS Context AgenticRetrieveStream
searches the context graph and may run a query. The Policy Checker then
matches recorded SQL to an approved template, reruns that template through
ExecuteSql, and picks official, exploratory, ask, stop, or denied. The
model never supplies an official number and never picks the outcome.
"""

from __future__ import annotations

import contextvars

import json
import math
import time
import re
import os
from datetime import date


from agent.sheets import _sourced, _write, build_lineage, provenance
from agent.v1_context import (
    build_messages,
    extract_source_queries,
    get_client,
)
from agent.v1_access import check_executed, dimension_status, load_access_policy, resolve_dataset, strip_unallowed_returned_columns
_DEFAULT_CHECK_EXECUTED = check_executed


def _check_executed(sql: str, rows, role: str, official_result: bool, policy: dict | None = None) -> str:
    if check_executed is _DEFAULT_CHECK_EXECUTED:
        return check_executed(sql, rows, role, official_result, dataset=resolve_dataset(policy=policy))
    return check_executed(sql, rows, role, official_result)
from agent.v1_policy import (
    catalog_by_id,
    compile_patterns,
    known_roles,
    load_policy,
    overlay_from_context,
)

from agent.reading_contract import OUTCOME_BY_DECISION, SCHEMA_VERSION, classify_failure_reason
from agent.v1_reading import ReadingError, exact_named_items, exact_named_metrics, parse_reading
from agent.v1_request import (
    role_permissions,
    subject_names,
)
from agent.v1_scope import (
    apply_role_scope,
    is_catalog_lookup,
    question_out_of_scope,
    restricted_output_columns,
    restricted_row_columns,
    dimension_permission_block,
    guard_exploratory_measures,
    role_scope,
    prove_result_scope,
    rows_within_scope,
    tables_from_sql,
)
from agent.v1_sql import bind_subject_sql, is_read_only

_CURRENT_READING = contextvars.ContextVar("v1_reading", default=None)
_CARRIED_NOTE = contextvars.ContextVar("v1_carried", default="")

# Decision labels and outcomes are shared via agent.reading_contract.OUTCOME_BY_DECISION.


def v1_enabled() -> bool:
    mode = os.environ.get("EXECUTION_MODE", "local").strip().lower() or "local"
    return mode in {"context", "aws_context"}


def _result(decision, reason, message, metric=None, label=None, extra=None) -> dict:
    payload = {
        "decision": decision,
        "outcome": OUTCOME_BY_DECISION[decision],
        "reason": reason,
        "reason_type": classify_failure_reason(decision, str(reason or "")),
        "schema_version": SCHEMA_VERSION,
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
    del prompt, history
    if not role:
        return _result("DENIED", "denied", "Sign in required. No role was provided, so no data is returned.")
    if role not in known_roles(policy):
        return _result("DENIED", "denied", "Sign in required. This role is unknown, so no data is returned.")
    perms = role_permissions(policy, role)
    if not perms.get("official") and not perms.get("exploratory"):
        return _result("DENIED", "denied", f"Role '{role}' is not authorized.")
    return None



def official_metrics_line(policy: dict) -> str:
    """Official metric ids from the loaded catalog: the synced local policy plus AWS Context metric nodes.

    The retrieval instruction stored in AWS Context has a 2048 character limit, so the
    current list is sent with each question instead of being written into the instruction.
    """
    ids = [str(metric_id) for metric_id in (policy.get("metrics") or {})]
    return "OFFICIAL_METRICS (from the metric catalog): " + (", ".join(ids) or "none")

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
    ds = resolve_dataset(policy=policy)
    denial = _check_executed(sql, rows or [], role, False, policy)
    if denial:
        return _result("DENIED", "denied", f"Role '{role}' is not authorized for that result.")
    rows = strip_unallowed_returned_columns(rows or [], role, dataset=ds)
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



_SESSION_STORE: dict[tuple[str, str, str], dict] = {}
_SESSION_TTL_SECONDS = 30 * 60
_LOST_CONTEXT = "I lost the earlier context. "


def _session_key(body: dict, role: str) -> tuple[str, str, str] | None:
    session = str(body.get("runtime_session_id") or body.get("session_id") or "").strip()
    if not session:
        return None
    identity = str(body.get("user_email") or body.get("caller_identity") or "").strip().lower()
    del role
    return (session, identity)


def _load_session(key):
    if key is None:
        return None
    item = _SESSION_STORE.get(key)
    if not item:
        return None
    if time.time() - float(item.get("saved_at") or 0) > _SESSION_TTL_SECONDS:
        _SESSION_STORE.pop(key, None)
        return None
    return list(item.get("record") or [])


def _save_session(key, record: list[dict]) -> None:
    if key is None:
        return
    _SESSION_STORE[key] = {"record": list(record[-5:]), "saved_at": time.time()}


def clear_session_store() -> None:
    _SESSION_STORE.clear()

def handle_v1_request(payload: dict, client=None) -> dict:
    _CURRENT_READING.set(None)
    _CARRIED_NOTE.set("")
    result = _handle_v1_request(payload, client)
    reading = _CURRENT_READING.get()
    if isinstance(result, dict) and reading is not None and "checked_reading" not in result:
        result["checked_reading"] = _snapshot(reading, result.get("decision"))
    note = _CARRIED_NOTE.get() or ""
    if isinstance(result, dict) and note and result.get("message") and not str(result.get("message")).startswith(note):
        result["message"] = note + str(result.get("message"))
    active_policy = (payload.get("policy") if isinstance(payload, dict) and isinstance(payload.get("policy"), dict) else None) or load_policy()
    if isinstance(result, dict) and reading is not None:
        result = _structural_match(result, reading, active_policy)
    if isinstance(result, dict) and reading is not None:
        result = _append_aggregate(result, reading, load_policy())
        result = _apply_rank_count(result, reading, load_policy())
        incomplete = _completeness_block(result, reading)
        if incomplete:
            incomplete["checked_reading"] = result.get("checked_reading")
            result = incomplete
    if isinstance(result, dict):
        _attach_lineage(result, str((payload or {}).get("prompt") or (payload or {}).get("input") or "").strip())
    body = payload if isinstance(payload, dict) else {}
    if isinstance(result, dict) and body.get("_lost_context") and result.get("message"):
        if not str(result.get("message")).startswith(_LOST_CONTEXT):
            result["message"] = _LOST_CONTEXT + str(result.get("message"))
    if isinstance(result, dict) and not body.get("_skip_session_save"):
        role = str(body.get("role") or "").strip().lower()
        key = _session_key(body, role)
        if key is not None:
            previous = _load_session(key) or []
            snap = dict(result.get("checked_reading") or {})
            if not snap:
                snap = {
                    "items": [],
                    "metrics": [],
                    "operation": [],
                    "breakdown": "none",
                    "filter": "none",
                    "period": "default",
                    "decision": result.get("decision"),
                    "verified": False,
                }
            if previous:
                snap["turn"] = int(previous[-1].get("turn") or 0) + 1
            else:
                snap["turn"] = len(_user_turns(body.get("history") or [])) + 1
            if snap.get("decision") not in {"ANSWER", "EXPLORATORY"}:
                snap["verified"] = False
            _save_session(key, previous + [snap])
    return result


def _placeholder_sql(sql: str) -> str:
    text = str(sql or "")
    text = re.sub(r"arn:aws:glue:[^:]+:[0-9]{12}:", "arn:aws:glue:<REGION>:<ACCOUNT_ID>:", text)
    return text


def _attach_lineage(result: dict, prompt: str) -> None:
    """Append a hidden _lineage write for each official query that created a sheet write."""
    if result.get("decision") != "ANSWER":
        return
    writes = [item for item in (result.get("writes") or []) if isinstance(item, dict) and item.get("sheet") != "_lineage"]
    if not writes:
        return
    policy = _overlay_shared_access(load_policy())
    parts = result.get("results") if isinstance(result.get("results"), list) and result.get("results") else None
    steps = []
    if parts and len(parts) == len(writes):
        paired = list(zip(writes, parts))
    else:
        paired = [(writes[0], {"metric": result.get("metric"), "sql": result.get("sql"), "source": result.get("metric_source")})]
        if len(writes) > 1 and parts:
            paired = list(zip(writes, parts))
    for write, part in paired:
        metric_id = str(part.get("metric") or result.get("metric") or "")
        spec = (policy.get("metrics") or {}).get(metric_id) or {}
        values = write.get("values") or []
        rules = spec.get("rules") or policy.get("rules") or []
        if isinstance(rules, str):
            rule_text = rules
        else:
            rule_text = ",".join(str(item) for item in rules)
        steps.append(
            {
                "step": metric_id,
                "target_tab": str(write.get("sheet") or ""),
                "as_of_utc": str(policy.get("as_of_utc") or ""),
                "row_count": max(len(values) - 1, 0),
                "handbook_rules": rule_text,
                "source": str(spec.get("source_table") or ""),
                "sql": _placeholder_sql(str(part.get("sql") or result.get("sql") or "")),
            }
        )
    state = {"applied_at_utc": "", "user_email": "", "as_of_utc": str(policy.get("as_of_utc") or ""), "steps": steps}
    target = str(writes[0].get("sheet") or "")
    result["writes"] = writes + [build_lineage(state, target, prompt)]




def _structural_match(result: dict, reading: dict, policy: dict | None = None) -> dict:
    """Stop before display when the reading and the executed query or rows disagree."""
    decision = result.get("decision")
    if decision not in {"ANSWER", "EXPLORATORY"}:
        return result
    subjects_cfg = (policy or {}).get("subjects") or {}
    known_ids = {str(item.get("id") or "") for item in (subjects_cfg.get("catalog") or []) if item.get("id")}
    id_pattern = str(subjects_cfg.get("id_pattern") or "").strip()
    if not id_pattern:
        access = load_access_policy(resolve_dataset(policy=policy))
        id_pattern = (access.item_id_pattern() or "") if access is not None else ""
    raw_items = [str(item) for item in reading.get("items_included") or [] if str(item).strip()]
    if known_ids:
        items = [item for item in raw_items if item in known_ids]
    elif id_pattern:
        items = [item for item in raw_items if re.fullmatch(id_pattern, item)]
    else:
        items = raw_items
    sql = str(result.get("sql") or "")
    exploratory = result.get("exploratory") or {}
    if not sql:
        sql = str(exploratory.get("sql") or "")
    rows = list(exploratory.get("rows") or [])
    if decision == "ANSWER" and items and sql:
        present = [item for item in items if item in sql]
        if id_pattern:
            sql_ids = set(re.findall(id_pattern, sql))
        elif known_ids:
            sql_ids = {cid for cid in known_ids if cid in sql}
        else:
            sql_ids = set()
        if sql_ids and not present:
            return _result("STOP", "coverage_mismatch", "The reading items do not match the executed query. No official answer is used.")
        if sql_ids and present and not set(items) <= sql_ids and sql_ids - set(items):
            return _result("STOP", "coverage_mismatch", "The reading items do not match the executed query. No official answer is used.")
    breakdown = str(reading.get("breakdown") or "none").strip().lower()
    if decision == "EXPLORATORY" and breakdown not in {"", "none"}:
        blob = sql.lower() + " " + " ".join(str(key).lower() for row in rows for key in row)
        if breakdown not in blob and not rows:
            return _result("STOP", "coverage_mismatch", "The reading breakdown does not match the executed query. No result is used.")
    return result

def _snapshot(reading: dict, decision) -> dict:
    verified = decision in {"ANSWER", "EXPLORATORY"}
    return {
        "items": list(reading.get("items_included") or []),
        "metrics": list(reading.get("metrics") or []),
        "operation": list(reading.get("operations") or []),
        "breakdown": reading.get("breakdown") or "none",
        "filter": reading.get("filters") or "none",
        "period": reading.get("period") or "default",
        "decision": decision,
        "verified": verified,
    }


def _user_turns(history) -> list[str]:
    turns = []
    for turn in history or []:
        if isinstance(turn, dict) and str(turn.get("role") or "user").lower() == "user":
            content = str(turn.get("content") or "").strip()
            if content:
                turns.append(content)
    return turns


def _record_text(record: list[dict]) -> str:
    lines = ["SESSION_RECORD oldest to newest. A turn with verified no is not a verified reading."]
    for item in record:
        lines.append(
            "turn {turn}: items={items}; metrics={metrics}; operation={operation}; breakdown={breakdown}; filter={filter}; period={period}; decision={decision}; verified={verified}".format(
                turn=item.get("turn"),
                items=",".join(item.get("items") or []) or "none",
                metrics=",".join(item.get("metrics") or []) or "none",
                operation=",".join(item.get("operation") or []) or "none",
                breakdown=item.get("breakdown") or "none",
                filter=item.get("filter") or "none",
                period=item.get("period") or "default",
                decision=item.get("decision") or "none",
                verified="yes" if item.get("verified") else "no",
            )
        )
    return "\n".join(lines)



def _rebuild_latest(history, role, client, body) -> list[dict]:
    """Rebuild only the most recent earlier user turn. Never replay the whole chat."""
    turns = _user_turns(history)
    if not turns:
        return []
    latest = turns[-1]
    replay = handle_v1_request(
        {
            "prompt": latest,
            "history": [],
            "role": role,
            "user_email": body.get("user_email") or "",
            "_internal_record": True,
            "_session_record": [],
            "_skip_session_save": True,
        },
        client,
    )
    snap = dict((replay or {}).get("checked_reading") or {})
    if not snap:
        snap = {
            "items": [],
            "metrics": [],
            "operation": [],
            "breakdown": "none",
            "filter": "none",
            "period": "default",
            "decision": (replay or {}).get("decision"),
            "verified": False,
        }
    snap["turn"] = len(turns)
    if snap.get("decision") not in {"ANSWER", "EXPLORATORY"}:
        snap["verified"] = False
    return [snap]

def _build_record(history, role, client) -> list[dict]:
    turns = _user_turns(history)
    record = []
    for index, text in enumerate(turns):
        earlier = [{"role": "user", "content": item} for item in turns[:index]]
        replay = handle_v1_request(
            {
                "prompt": text,
                "history": earlier,
                "role": role,
                "_session_record": list(record[-5:]),
                "_replay": True,
            },
            client,
        )
        snap = dict((replay or {}).get("checked_reading") or {})
        if not snap:
            snap = {
                "items": [],
                "metrics": [],
                "operation": [],
                "breakdown": "none",
                "filter": "none",
                "period": "default",
                "decision": (replay or {}).get("decision"),
                "verified": False,
            }
        snap["turn"] = index + 1
        if snap.get("decision") not in {"ANSWER", "EXPLORATORY"}:
            snap["verified"] = False
        record.append(snap)
    return record[-5:]



_CATALOG_DATES: dict[tuple[str, str, str], dict[str, str]] | None = {}


def _catalog_dates_cache_key(policy: dict) -> tuple[str, str, str]:
    ds = resolve_dataset(policy=policy) or str(policy.get("dataset_id") or policy.get("policy_id") or "")
    return (ds, os.environ.get("AGENT_CONTEXT_ID", "").strip(), os.environ.get("GLUE_DATABASE", "").strip())


def _catalog_dates(runtime, policy) -> dict[str, str]:
    """Catalog item dates from the declared entity table and date column. Empty when unavailable."""
    global _CATALOG_DATES
    if _CATALOG_DATES is None:
        _CATALOG_DATES = {}
    cache_key = _catalog_dates_cache_key(policy)
    if cache_key in _CATALOG_DATES:
        return _CATALOG_DATES[cache_key]
    subjects = policy.get("subjects") or {}
    access = load_access_policy(resolve_dataset(policy=policy))
    table = str(subjects.get("table") or (access.entity_table() if access is not None else "") or "").strip()
    date_col = str(subjects.get("date_column") or (access.catalog_date_column() if access is not None else "") or "").strip()
    if not table or not date_col:
        return {}
    dates: dict[str, str] = {}
    id_col = str(subjects.get("id_column") or (access.entity_id_column() if access is not None else "") or "id")
    sql = (
        'SELECT DISTINCT "' + id_col + '", "' + date_col + '" FROM '
        '"arn:aws:glue:<REGION>:<ACCOUNT_ID>:table/<GLUE_DATABASE>/' + table + '"'
    )
    try:
        rows = runtime.execute_sql(sql, [table])
    except Exception:
        rows = []
    for row in rows or []:
        item = str(row.get(id_col) or "").strip()
        start = str(row.get(date_col) or "").strip()
        if item and len(start) >= 4 and start[:4].isdigit():
            dates[item] = start[:10]
    known = {str(item.get("id") or "") for item in subjects.get("catalog") or []}
    if dates and known and not (set(dates) & known):
        dates = {}
    if dates:
        _CATALOG_DATES[cache_key] = dates
    return dates


def _session_items(record) -> list[str]:
    ordered = []
    for item in record or []:
        for subject in item.get("items") or []:
            if subject and subject not in ordered:
                ordered.append(subject)
    return ordered


def _session_items_text(record, policy) -> str:
    ordered = _session_items(record)
    if not ordered:
        return "SESSION_ITEMS oldest to newest: none"
    names = subject_names(policy, ordered)
    bits = [f"{index}. {subject} {name}" for index, (subject, name) in enumerate(zip(ordered, names), start=1)]
    return "SESSION_ITEMS oldest to newest: " + "; ".join(bits)


def _named_metrics(prompt, policy) -> list[str]:
    """Defined metrics named in the latest question, by id, label, or alias. Longest name wins."""
    blob = (prompt or "").lower()
    spans = []
    for metric_id, spec in (policy.get("metrics") or {}).items():
        names = [metric_id, str(spec.get("label") or "")]
        names.extend(str(item) for item in spec.get("aliases") or [])
        for name in names:
            token = name.strip().lower()
            if not token:
                continue
            start = 0
            while True:
                index = blob.find(token, start)
                if index < 0:
                    break
                before = blob[index - 1] if index else " "
                after_index = index + len(token)
                after = blob[after_index] if after_index < len(blob) else " "
                if not (before.isalnum() or before == "_") and not (after.isalnum() or after == "_"):
                    spans.append((index, after_index, metric_id, len(token)))
                start = index + 1
    spans.sort(key=lambda item: (-item[3], item[0]))
    taken = []
    found = []
    for start, end, metric_id, _length in spans:
        if any(not (end <= left or start >= right) for left, right in taken):
            continue
        taken.append((start, end))
        if metric_id not in found:
            found.append(metric_id)
    return found



def _metric_allowed_for_role(policy, role, metric_id) -> bool:
    perms = role_permissions(policy, role)
    allowed = {str(item) for item in perms.get("metrics") or []}
    return bool(perms.get("official")) and (not allowed or metric_id in allowed)


def _metric_cross_check(prompt, reading, policy, role, previous_metrics) -> dict | None:
    named = _named_metrics(prompt, policy)
    if not named:
        return None
    present = set(reading.get("metrics") or [])
    missing = [metric for metric in named if metric not in present]
    if reading.get("metrics_followup") == "replace":
        missing = [metric for metric in missing if metric not in set(previous_metrics or [])]
    # If the reading already kept a metric the question named, do not ask about
    # another named metric. A named metric can be mentioned without being requested.
    if missing and any(metric in present for metric in named):
        missing = [metric for metric in missing if not _metric_allowed_for_role(policy, role, metric)]
    if not missing:
        return None
    perms = role_permissions(policy, role)
    allowed = {str(item) for item in perms.get("metrics") or []}
    for metric_id in missing:
        if not perms.get("official") or (allowed and metric_id not in allowed):
            return _result("DENIED", "denied", f"Role '{role}' is not authorized for official reports.", metric_id)
    return _result("ASK", "ambiguous", "A named metric is missing from the reading. Please confirm the metric.")


def _missing_catalog_items(runtime, policy, subjects) -> dict | None:
    dates = _catalog_dates(runtime, policy)
    if not dates:
        return None
    missing = [item for item in subjects or [] if item not in dates]
    if missing:
        return _result("STOP", "missing_data", "A selected item is not in the catalog data. No estimate is used.")
    return None


def _requested_period_block(reading, policy, runtime, subjects) -> dict | None:
    requested = str(reading.get("requested_period") or "none").strip().lower()
    if requested in {"", "none"}:
        return None
    missing = _missing_catalog_items(runtime, policy, subjects)
    if missing:
        return missing
    if requested == "unclear":
        return _result("ASK", "ambiguous", "Please clarify the period.")
    if requested == "other":
        return _result("STOP", "missing_data", "That period is not a catalog period. No estimate is used.")
    if not requested.isdigit():
        return _result("ASK", "ambiguous", "That period label cannot be checked against catalog dates.")
    dates = _catalog_dates(runtime, policy)
    if not dates:
        return _result("ASK", "ambiguous", "Catalog dates are not available to check the requested period.")
    years = {value[:4] for value in dates.values()}
    if requested not in years:
        return _result("STOP", "missing_data", "That period is not in the catalog dates. No estimate is used.")
    selected = [dates.get(item, "")[:4] for item in subjects or []]
    if selected and requested not in selected:
        return _result("STOP", "missing_data", "The requested period does not match the selected catalog dates. No estimate is used.")
    missing_items = [item for item in subjects or [] if item not in dates]
    if missing_items and dates:
        return _result("STOP", "missing_data", "A selected item is not in the catalog dates. No estimate is used.")
    return None


def _resolve_item_reference(reading, record, policy) -> dict | None:
    reference = str(reading.get("item_reference") or "none").strip().lower()
    if reference in {"", "none"}:
        return None
    if reference == "unclear":
        return _result("ASK", "ambiguous", "Which earlier item should I use? Please name it.")
    ordered = _session_items(record)
    positions = [part.strip() for part in reference.split(",") if part.strip()]
    if not positions or any(not part.isdigit() for part in positions):
        return _result("ASK", "ambiguous", "Which earlier item should I use? Please name it.")
    resolved = []
    for part in positions:
        index = int(part)
        if index < 1 or index > len(ordered):
            return _result("ASK", "ambiguous", "That earlier item is not in the session list. Please name it.")
        subject = ordered[index - 1]
        if subject not in resolved:
            resolved.append(subject)
    listed = [item for item in (reading.get("items_included") or []) if item]
    action = str(reading.get("items_followup") or "").strip().lower()
    if action == "add" and listed:
        merged = list(resolved)
        for subject in listed:
            if subject not in merged:
                merged.append(subject)
        reading["items_included"] = merged
    elif action == "replace" and listed:
        reading["items_included"] = listed
    elif action == "keep":
        reading["items_included"] = resolved
    elif listed and set(listed) != set(resolved) and not (set(listed) <= set(ordered)):
        return _result("ASK", "ambiguous", "The follow-up item reference conflicts with the named items. Please clarify which items to use.")
    else:
        reading["items_included"] = resolved
    return None


def _aggregate_kind(operations) -> str:
    ops = set(operations or [])
    if "average" in ops and "total" in ops:
        return "both"
    if "average" in ops:
        return "average"
    if "total" in ops:
        return "total"
    return "none"


def _apply_rank_count(result, reading, policy) -> dict:
    if result.get("decision") != "ANSWER":
        return result
    rank_count = str(reading.get("rank_count") or "none").strip().lower()
    operations = list(reading.get("operations") or [])
    if rank_count in {"", "none", "all"}:
        return result
    if rank_count == "unclear" or not rank_count.isdigit():
        return _result("ASK", "ambiguous", "Please clarify how many ranked items to show.")
    if "rank" not in operations:
        return result
    if set(operations) & {"difference", "ratio", "compare"}:
        return result
    n = int(rank_count)
    writes = [item for item in (result.get("writes") or []) if isinstance(item, dict) and item.get("sheet") != "_lineage"]
    if not writes:
        return result
    values = writes[0].get("values") or []
    shown = max(len(values) - 1, 0)
    if n <= 0 or n > shown:
        return _result("ASK", "ambiguous", "The requested rank count does not match the ranked items.")
    if shown == n:
        return result
    kept = values[: n + 1]
    names = [str(row[0]) for row in kept[1:]]
    result = dict(result)
    result["writes"] = [dict(writes[0], values=kept)] + [item for item in (result.get("writes") or []) if isinstance(item, dict) and item.get("sheet") == "_lineage"]
    message = str(result.get("message") or "")
    result["message"] = message + " Rank count: " + str(n) + ". Shown: " + ", ".join(names) + "."
    result["rank_count"] = n
    return result


def _completeness_block(result, reading) -> dict | None:
    if result.get("decision") != "ANSWER":
        return None
    message = str(result.get("message") or "")
    operations = set(reading.get("operations") or [])
    missing = []
    if "difference" in operations and "Difference:" not in message:
        missing.append("difference")
    if "ratio" in operations and "Ratio:" not in message:
        missing.append("ratio")
    if "compare" in operations and "Compared values:" not in message and "Operation: compare" not in message and "compare" not in message.lower():
        missing.append("compare")
    if "rank" in operations and "Rank:" not in message and "rank" not in message.lower():
        missing.append("rank")
    if "average" in operations and "Average:" not in message:
        missing.append("average")
    if "total" in operations and "Total:" not in message:
        missing.append("total")
    rank_count = str(reading.get("rank_count") or "none").strip().lower()
    if rank_count.isdigit() and "rank" in operations and not (operations & {"difference", "ratio", "compare"}):
        writes = [item for item in (result.get("writes") or []) if isinstance(item, dict) and item.get("sheet") != "_lineage"]
        shown = max(len((writes[0].get("values") or [])) - 1, 0) if writes else 0
        if shown != int(rank_count):
            missing.append("rank count")
    if not missing:
        return None
    return _result("ASK", "incomplete", "The official reply does not include every requested part. Please confirm the request.")


def _append_aggregate(result, reading, policy) -> dict:
    if result.get("decision") != "ANSWER":
        return result
    kind = _aggregate_kind(reading.get("operations") or [])
    if kind == "none":
        return result
    writes = [item for item in (result.get("writes") or []) if isinstance(item, dict) and item.get("sheet") != "_lineage"]
    if not writes:
        return result
    numbers = []
    for row in (writes[0].get("values") or [])[1:]:
        if len(row) < 2:
            continue
        value = row[1]
        if isinstance(value, dict):
            value = value.get("value", value.get("v"))
        text = str(value).strip()
        if text.startswith("="):
            text = text[1:]
        text = text.split("+", 1)[0].strip()
        try:
            numbers.append(float(text))
        except (TypeError, ValueError):
            continue
    if not numbers:
        return result
    bits = []
    if kind in {"average", "both"}:
        bits.append(f"Average: {sum(numbers) / len(numbers):.6g}")
    if kind in {"total", "both"}:
        bits.append(f"Total: {sum(numbers):.6g}")
    result = dict(result)
    result["message"] = str(result.get("message") or "") + " " + ". ".join(bits) + "."
    return result



def _overlay_shared_access(policy: dict) -> dict:
    """Replace V1 access declarations with the shared access rulebook."""
    access = load_access_policy(resolve_dataset(policy=policy))
    merged = json.loads(json.dumps(policy))
    if access is None:
        merged["role_permissions"] = {}
        merged["dimensions"] = []
        return merged
    roles = {}
    for role, decl in (access.roles or {}).items():
        columns = []
        for item in decl.get("exploratoryColumns") or []:
            columns.append(str(item).split(".")[-1])
        for item in decl.get("exploratoryDerived") or []:
            if str(item) not in columns:
                columns.append(str(item))
        metrics = [
            metric_id
            for metric_id, spec in (access.metrics or {}).items()
            if role in (spec.get("roles") or [])
        ]
        scope = {}
        raw_scope = decl.get("scope") or {}
        values = [str(item) for item in raw_scope.get("values") or []]
        for column in raw_scope.get("columns") or []:
            scope[str(column).split(".")[-1]] = values
        roles[role] = {
            "official": bool(decl.get("official")),
            "metrics": metrics if decl.get("official") else [],
            "exploratory": bool(columns) or bool(decl.get("exploratoryDerived")),
            "columns": columns,
        }
        if scope:
            roles[role]["scope"] = scope
    merged["role_permissions"] = roles
    merged["known_roles"] = sorted(roles)
    merged["allowed_roles"] = sorted(roles)
    exploratory = dict(merged.get("exploratory") or {})
    exploratory["roles"] = {role: {"columns": roles[role].get("columns") or []} for role in roles}
    merged["exploratory"] = exploratory
    merged["derived_outputs"] = {
        str(dname).lower(): [str(c).lower() for c in ((dspec or {}).get("outputColumns") or [])]
        for dname, dspec in (access.derived or {}).items()
    }
    dimensions = []
    for dim_id, spec in (access.dimensions or {}).items():
        local_id = access.dimension_local_id(dim_id)
        dim_entry = {
            "id": local_id,
            "aliases": [],
            "official": False,
            "official_roles": [],
            "exploratory_roles": sorted(roles),
            "access_id": dim_id,
            "columns": list((spec or {}).get("columns") or []),
            "extra_columns": list((spec or {}).get("extraColumns") or []),
        }
        pref_table = str((spec or {}).get("preferredTable") or "").strip()
        if pref_table:
            dim_entry["preferred_table"] = pref_table
        dimensions.append(dim_entry)
    merged["dimensions"] = dimensions
    return merged


def _handle_v1_request(payload: dict, client=None) -> dict:
    """Run the V1 path. Tests pass a stub client and never call AWS."""
    body = payload if isinstance(payload, dict) else {}
    prompt = str(body.get("prompt") or body.get("input") or "").strip()
    history = body.get("history") or []
    role = str(body.get("role") or "").strip().lower()
    policy = _overlay_shared_access(load_policy())
    denied = _deny_before_retrieve(prompt, role, policy, history)
    if denied:
        denied["agent_called"] = False
        return denied

    runtime = client or get_client()
    policy = _load_catalog(runtime, policy)

    lost_context = False
    if body.get("_internal_record"):
        record = list(body.get("_session_record") or [])
    else:
        saved = _load_session(_session_key(body, role))
        if saved is not None:
            record = saved
        elif history:
            record = _rebuild_latest(history, role, runtime, body)
            lost_context = True
        else:
            record = []
    body["_lost_context"] = lost_context
    recent = [{"role": "user", "content": item} for item in _user_turns(history)[-2:]]
    context_prompt = prompt
    if record:
        context_prompt = _record_text(record) + chr(10) + _session_items_text(record, policy) + chr(10) + "LATEST_QUESTION" + chr(10) + prompt
    try:
        retrieve = runtime.retrieve(build_messages(official_metrics_line(policy) + chr(10) + context_prompt, recent))
    except Exception:
        try:
            retrieve = runtime.retrieve(build_messages(official_metrics_line(policy) + chr(10) + context_prompt, recent))
        except Exception:
            return _result("ASK", "system_error", "A transient read error occurred. Please retry.")
    answer_text = str((retrieve or {}).get("answer") or "")
    first_source_queries = extract_source_queries(retrieve)
    source_queries = list(first_source_queries)
    lowered = answer_text.lower()
    missing_phrases = [str(item).lower() for item in policy.get("missing_answer_phrases") or []]
    unavailable_phrases = [str(item).lower() for item in policy.get("unavailable_phrases") or ["unavailable", "not available", "cannot access", "no authorized"]]

    try:
        reading = parse_reading(answer_text, policy)
    except ReadingError:
        retry_prompt = context_prompt + chr(10) + "Return one READING block. Use only the listed value for each field."
        try:
            retrieve = runtime.retrieve(build_messages(official_metrics_line(policy) + chr(10) + retry_prompt, recent))
        except Exception:
            return _result("ASK", "system_error", "A transient read error occurred while retrying the reading block.")
        answer_text = str((retrieve or {}).get("answer") or "")
        retry_queries = extract_source_queries(retrieve)
        # Preserve first reply's non-catalog queries when retry returns only a READING block
        if any(q.get("sql") and not is_catalog_lookup(q["sql"], policy) for q in retry_queries):
            source_queries = retry_queries
        elif first_source_queries:
            source_queries = first_source_queries
        else:
            source_queries = retry_queries
        lowered = answer_text.lower()
        try:
            reading = parse_reading(answer_text, policy)
        except ReadingError:
            return _result("ASK", "system_error", "The reading block is missing or not valid. No official answer is used.")

    _CURRENT_READING.set(reading)


    if reading.get("used_all") and not reading.get("items_included"):
        return _result("STOP", "missing_data", "Every catalog item was excluded. No official answer is used.")
    if not reading.get("used_all") and set(reading.get("included_raw") or []) & set(reading.get("items_excluded") or []):
        return _result("ASK", "ambiguous", "An item cannot be both included and excluded.")
    if not reading.get("items_included") and reading.get("metrics"):
        return _result("ASK", "ambiguous", str(policy.get("ambiguous_subject_message") or "Which catalog item should I use?"))

    if reading.get("restricted") == "denied":
        return _result("DENIED", "denied", "Contact information is denied. No data is returned.")
    if reading.get("restricted") == "unclear":
        return _result("ASK", "ambiguous", "Please clarify whether restricted contact data is requested.")
    candidates = list(reading.get("candidates") or [])
    identification = reading.get("identification") or {}
    if len(candidates) > 1 and any(kind != "exact" for kind in identification.values()):
        reading["identification_unclear"] = True
    if reading.get("identification_unclear") or reading.get("ambiguous"):
        names = subject_names(policy, list(reading.get("candidates") or []))
        message = "Which catalog item should I use?"
        if names:
            message = "Which catalog item should I use: " + ", ".join(names) + "?"
        return _result("ASK", "ambiguous", message)
    raw_measures_field = [m for m in (reading.get("raw_measures") or []) if m]
    if reading.get("metric_choice") == "other" and (
        reading.get("request_kind") == "exploratory"
        or (reading.get("request_kind") != "other" and bool(raw_measures_field))
    ):
        reading["metrics"] = []
        reading["request_kind"] = "exploratory"
    elif reading.get("metric_choice") == "other" or reading.get("request_kind") == "other":
        return _result("STOP", "unsupported_metric", "That measure is not an official metric. No estimate is used.")
    if reading.get("metric_choice") == "unclear" or reading.get("request_kind") == "unclear":
        return _result("ASK", "ambiguous", "Please clarify the metric.")
    if reading.get("advice_requested"):
        return _result("STOP", "recommendation", "A recommendation is not an official answer.")
    unanswered_part = str(reading.get("unanswered") or "").strip()
    if unanswered_part and reading.get("request_kind") != "mixed":
        return _result("STOP", "missing_data", "Part of the question cannot be answered. No estimate is used.")

    _CARRIED_NOTE.set("")
    early_perms = role_permissions(policy, role)
    early_allowed = {str(item) for item in early_perms.get("metrics") or []}
    for metric_id in reading.get("metrics") or []:
        if not early_perms.get("official") or (early_allowed and metric_id not in early_allowed):
            return _result("DENIED", "denied", f"Role '{role}' is not authorized for official reports.", metric_id)
    previous_metrics = []
    if record:
        previous_metrics = list((record[-1] or {}).get("metrics") or [])
        carry = _apply_record(reading, record, policy)
        if isinstance(carry, dict):
            return carry
        _CARRIED_NOTE.set(carry or "")
        reference_block = _resolve_item_reference(reading, record, policy)
        if reference_block:
            return reference_block
    elif str(reading.get("item_reference") or "none").strip().lower() not in {"", "none"}:
        return _result("ASK", "ambiguous", "Which earlier item should I use? Please name it.")

    if not body.get("_internal_record") and not body.get("_replay"):
        metric_block = _metric_cross_check(prompt, reading, policy, role, previous_metrics)
        if metric_block:
            return metric_block

    subjects = list(reading.get("items_included") or [])
    excluded = list(reading.get("items_excluded") or [])
    carried = _carried_restriction(prompt, history, policy, role, reading)
    if carried:
        return carried

    metrics = list(reading.get("metrics") or [])
    breakdown_id = str(reading.get("breakdown") or "").strip()
    if breakdown_id.lower() == "other":
        return _result("STOP", "unsupported_metric", "That breakdown dimension is not defined. No total is substituted.")
    if breakdown_id.lower() == "unclear":
        return _result("ASK", "ambiguous", "Please clarify the breakdown.")

    if not metrics:
        return _lower_or_stop(runtime, policy, prompt, answer_text, source_queries, role, reading)

    filters = _parse_filters(reading.get("filters") or "", policy)
    if filters is None:
        return _result("STOP", "unsupported_metric", "A filter could not be read. No official answer is used.")
    catalog_filters = _catalog_selection_filters(filters)
    filters = _row_filters(filters)
    if catalog_filters and reading.get("items_included"):
        # A date or attribute that only selects catalog items is not the measured period.
        if str(reading.get("period") or "").strip().lower() == "other":
            reading["period"] = str(policy.get("default_period") or "default")
        reading["filters"] = "none" if not filters else reading.get("filters")

    period_block = _period_block(reading, policy, metrics)
    if period_block:
        return period_block
    requested_block = _requested_period_block(reading, policy, runtime, list(reading.get("items_included") or []))
    if requested_block:
        return requested_block
    if _filters_out_of_scope(filters, policy, role) or _reading_scope_denied(reading, policy, role):
        return _result("DENIED", "denied", f"Role '{role}' is not authorized for that scope.")

    operations = _normalize_operations(list(reading.get("operations") or []), subjects, breakdown_id)
    reading["operations"] = operations
    ops = list(reading.get("operations") or [])
    breakdown_only = (
        bool(breakdown_id)
        and breakdown_id.lower() not in {"none", ""}
        and set(ops) <= {"breakdown"}
        and not unanswered_part
    )
    mixed = (
        reading.get("request_kind") == "mixed"
        and bool(breakdown_id)
        and breakdown_id.lower() not in {"none", ""}
        and not breakdown_only
    )
    if reading.get("request_kind") == "mixed" and unanswered_part and not mixed:
        official = _official_parts(runtime, policy, role, metrics, subjects, excluded, source_queries, operations, reading)
        if official.get("decision") == "ANSWER":
            official = dict(official)
            official["message"] = str(official.get("message") or "") + " The other part cannot be answered. No estimate is used."
            official["reason"] = "mixed"
            return official
        return official
    if mixed:
        dimension = next((item for item in policy.get("dimensions") or [] if str(item.get("id")) == breakdown_id), None)
        if not dimension:
            return _result("STOP", "unsupported_metric", "That breakdown dimension is not defined. No total is substituted.")
        item_ops = set(operations) & {"compare", "difference", "ratio"}
        if "rank" in operations and not item_ops:
            # A rank plus a dimension breakdown ranks that dimension, not the catalog items.
            return _breakdown_outcome(runtime, policy, prompt, answer_text, source_queries, role, dimension)
        official = _official_parts(runtime, policy, role, metrics, subjects, excluded, source_queries, operations, reading)
        exploratory = _breakdown_outcome(runtime, policy, prompt, answer_text, source_queries, role, dimension)
        return _mixed_result(official, exploratory)
    if filters:
        outcome = _filter_outcome(runtime, policy, prompt, source_queries, role, filters)
        return _apply_typed_filters(outcome, filters)
    if ("breakdown" in operations or breakdown_id) and breakdown_id:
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




def _select_record(reading, record):
    refers = str(reading.get("refers_to") or "none").strip().lower()
    actions = {reading.get("items_followup"), reading.get("metrics_followup"), reading.get("breakdown_followup"), reading.get("filter_followup"), reading.get("period_followup")}
    if refers in {"", "none"} and not reading.get("refers_stated") and actions & {"keep", "add", "replace"}:
        refers = "latest"
    if refers in {"", "none"}:
        return None, None
    if refers == "latest":
        return record[-1], None
    if refers.isdigit():
        wanted = int(refers)
        for item in record:
            if int(item.get("turn") or 0) == wanted:
                return item, None
        return None, _result("ASK", "ambiguous", "That earlier turn is not in the session record.")
    return None, _result("ASK", "ambiguous", "Please clarify which earlier turn to use.")


def _apply_record(reading, record, policy):
    actions = [
        reading.get("items_followup"),
        reading.get("metrics_followup"),
        reading.get("breakdown_followup"),
        reading.get("filter_followup"),
        reading.get("period_followup"),
    ]
    if "unclear" in actions or str(reading.get("refers_to") or "").lower() == "unclear":
        return _result("ASK", "ambiguous", "The follow-up is unclear. Please restate the item and metric.")
    target, error = _select_record(reading, record)
    if error:
        return error
    if target is None:
        return ""
    if not target.get("verified"):
        return _result("ASK", "ambiguous", "That earlier turn was not a verified reading. Please restate the item and metric.")
    carried = []
    carried_metrics = []
    excluded = set(reading.get("items_excluded") or [])
    if reading.get("items_followup") in {"add", "keep"}:
        items = list(reading.get("items_included") or [])
        for item in target.get("items") or []:
            if item in excluded:
                continue
            if item not in carried:
                carried.append(item)
            if item not in items:
                items.append(item)
        reading["items_included"] = items
    elif reading.get("items_followup") == "replace":
        previous = list(target.get("items") or [])
        items = list(reading.get("items_included") or [])
        if excluded:
            kept = [item for item in previous if item not in excluded]
            merged = []
            for item in kept + items:
                if item not in merged and item not in excluded:
                    merged.append(item)
            reading["items_included"] = merged or items
        elif items:
            # Replacement keeps the full set the reading listed, including items named again.
            reading["items_included"] = items
    if reading.get("metrics_followup") in {"add", "keep"}:
        metrics = list(reading.get("metrics") or [])
        for metric in target.get("metrics") or []:
            if metric not in carried_metrics:
                carried_metrics.append(metric)
            if metric not in metrics:
                metrics.append(metric)
        reading["metrics"] = metrics
    elif reading.get("metrics_followup") == "replace":
        # The reading lists the full metric set to use afterward.
        reading["metrics"] = list(reading.get("metrics") or [])
    if reading.get("breakdown_followup") in {"keep", "add"} and not reading.get("breakdown"):
        reading["breakdown"] = "" if target.get("breakdown") in {None, "none"} else target.get("breakdown")
    if reading.get("period_followup") in {"keep", "add"}:
        if str(reading.get("period") or "default") == "default" and target.get("period"):
            reading["period"] = target.get("period")
    previous_filter = str(target.get("filter") or "none")
    current_filter = str(reading.get("filters") or "none")
    if previous_filter.lower() != "none":
        action = reading.get("filter_followup") or "none"
        if action in {"keep", "add"}:
            if current_filter.lower() == "none":
                reading["filters"] = previous_filter
        elif action == "replace":
            pass
        elif current_filter.lower() == "none":
            return _result("ASK", "ambiguous", "Please say whether the earlier filter should be kept or dropped.")
    bits = []
    if carried:
        bits.append(", ".join(subject_names(policy, carried)))
    if carried_metrics:
        bits.append(", ".join(carried_metrics))
    if reading.get("filter_followup") in {"keep", "add"} and str(reading.get("filters") or "none").lower() != "none":
        bits.append("filter " + str(reading.get("filters")))
    if reading.get("period_followup") in {"keep", "add"} and str(reading.get("period") or "default") != "default":
        bits.append("period " + str(reading.get("period")))
    if not bits:
        return ""
    return "Using " + "; ".join(bits) + " from your earlier question. "


def _is_followup(reading: dict) -> bool:
    actions = {reading.get("items_followup"), reading.get("metrics_followup"), reading.get("followup")}
    return bool(actions & {"keep", "replace", "add"})




def _apply_followup(reading: dict, previous: dict | None) -> None:
    if not previous:
        return
    excluded = set(reading.get("items_excluded") or [])
    prev_items = [item for item in previous.get("items_included") or [] if item not in excluded]
    prev_metrics = list(previous.get("metrics") or [])
    items = list(reading.get("items_included") or [])
    metrics = list(reading.get("metrics") or [])
    item_action = reading.get("items_followup") or reading.get("followup")
    metric_action = reading.get("metrics_followup") or reading.get("followup")
    if item_action in {"add", "keep"}:
        for item in prev_items:
            if item not in items:
                items.append(item)
    elif item_action == "replace" and any(item not in prev_items for item in items):
        items = [item for item in items if item not in set(prev_items)] or items
    if metric_action in {"add", "keep"}:
        for metric in prev_metrics:
            if metric not in metrics:
                metrics.append(metric)
    elif metric_action == "replace" and any(metric not in prev_metrics for metric in metrics):
        metrics = [metric for metric in metrics if metric not in set(prev_metrics)] or metrics
    reading["items_included"] = items
    reading["metrics"] = metrics


def _normalize_operations(operations, subjects, breakdown) -> list[str]:
    ops = list(operations)
    count = len(subjects)
    calculated = [op for op in ops if op in {"compare", "difference", "ratio", "rank"}]
    if "single" in ops and calculated:
        ops = [op for op in ops if op != "single"]
    if "breakdown" in ops and not breakdown:
        ops = [op for op in ops if op != "breakdown"]
    if "single" in ops and count > 1 and not calculated:
        ops = ["compare" if op == "single" else op for op in ops]
    if not ops:
        ops = ["single"] if count <= 1 else ["compare"]
    return ops


def _official_parts(runtime, policy, role, metrics, subjects, excluded, source_queries, operations, reading):
    perms = role_permissions(policy, role)
    allowed_metrics = {str(item) for item in perms.get("metrics") or []}
    built = []
    for metric_id in metrics:
        if not perms.get("official") or (allowed_metrics and metric_id not in allowed_metrics):
            return _result("DENIED", "denied", f"Role '{role}' is not authorized for official reports.", metric_id)
        if metric_id not in (policy.get("templates") or {}):
            return _result("STOP", "unsupported_metric", "An official metric needs a verified query template.", metric_id)
        outcome = _official_metric(runtime, policy, role, metric_id, subjects, excluded, source_queries, operations, reading)
        if outcome.get("decision") != "ANSWER":
            return outcome
        built.append(outcome)
    if not built:
        return _result("ASK", "ambiguous", "Please name one official metric.")
    if len(built) == 1:
        return built[0]
    return _combine_official(built)


def _mixed_result(official: dict, exploratory: dict) -> dict:
    official_ok = official.get("decision") == "ANSWER"
    exploratory_ok = exploratory.get("decision") == "EXPLORATORY"
    if official_ok and exploratory_ok:
        combined = dict(official)
        combined["decision"] = "ANSWER"
        combined["outcome"] = "official"
        combined["reason"] = "mixed"
        combined["message"] = (
            "Official part: " + str(official.get("message") or "")
            + " Exploratory part, not in the rulebook yet: " + str(exploratory.get("message") or "")
        )
        combined["exploratory"] = exploratory.get("exploratory")
        return combined
    if official_ok:
        combined = dict(official)
        combined["message"] = (
            "Official part: " + str(official.get("message") or "")
            + " Exploratory part is missing: " + str(exploratory.get("message") or "")
        )
        return combined
    if exploratory_ok:
        combined = dict(exploratory)
        combined["message"] = (
            "Exploratory part, not in the rulebook yet: " + str(exploratory.get("message") or "")
            + " Official part is missing: " + str(official.get("message") or "")
        )
        return combined
    return official




def _rerun_exploratory(runtime, policy, prompt, answer_text, source_queries, metric, role) -> dict:
    perms = role_permissions(policy, role)
    if not perms.get("exploratory"):
        return _result("DENIED", "denied", f"Role '{role}' is not authorized.")
    sql = next((item["sql"] for item in source_queries if item.get("sql") and not is_catalog_lookup(item["sql"], policy)), "")
    if not sql:
        # Missing exploratory SQL is a system/retrieval gap, NEVER a false access denial.
        return _result("STOP", "system_error", "No exploratory query was returned for that request. No estimate is used.")
    if re.match(r"^\s*SELECT\s+\*\s+FROM\b", sql, re.I):
        exp_tables = tables_from_sql(sql)
        if len(exp_tables) == 1:
            tname = exp_tables[0]
            tcols = [c.split(".", 1)[1] for c in (perms.get("exploratory_columns") or []) if c.startswith(tname + ".")]
            if tcols:
                proj = ", ".join(f'"{c}"' for c in tcols)
                sql = re.sub(r"^(\s*SELECT\s+)\*(\s+FROM\b)", rf"\1{proj}\2", sql, count=1, flags=re.I)
    sql = apply_role_scope(sql, policy, role)
    rows = []
    tables = tables_from_sql(sql)
    if sql and runtime is not None:
        try:
            rows = runtime.execute_sql(sql, tables)
        except Exception:
            rows = []
    denial = _check_executed(sql, rows, role, False, policy)
    if denial:
        return _result("DENIED", "denied", f"Role '{role}' is not authorized for that result.")
    return _exploratory(policy, prompt, "", sql, metric, role, rows, source_queries)


def _lower_unofficial(runtime, policy, prompt, answer_text, source_queries, role, unofficial) -> dict:
    perms = role_permissions(policy, role)
    if not perms.get("exploratory"):
        return _result("DENIED", "denied", f"Role '{role}' is not authorized.")
    return _rerun_exploratory(runtime, policy, prompt, answer_text, source_queries, unofficial, role)


def _breakdown_outcome(runtime, policy, prompt, answer_text, source_queries, role, breakdown) -> dict:
    breakdown = breakdown or {}
    # Dimension access is decided by the shared SQL and row check after execution.
    if role_permissions(policy, role).get("exploratory") or role_permissions(policy, role).get("official"):
        return _rerun_exploratory(runtime, policy, prompt, answer_text, source_queries, breakdown.get("id"), role)
    return _result("DENIED", "denied", f"Role '{role}' is not authorized for that breakdown.")


def _known_filter_dimensions(policy: dict) -> set[str]:
    known = set(scope_columns(policy))
    known.update(str(item.get("id") or "") for item in policy.get("dimensions") or [])
    return {item for item in known if item}


def _allowed_filter_values(policy: dict, dimension: str) -> set[str]:
    values = set()
    for item in (policy.get("scope_columns") or {}).get(dimension) or []:
        values.add(str(item).lower())
    return values


def _parse_filters(text: str, policy: dict):
    raw = (text or "").strip()
    if not raw or raw.lower() == "none":
        return []
    known = _known_filter_dimensions(policy)
    parsed = []
    current_dimension = ""
    current_mode = "include"
    for part in raw.split(","):
        piece = part.strip()
        if not piece:
            continue
        mode = "include"
        dimension = ""
        value = ""
        if "!=" in piece or "<>" in piece:
            sep = "!=" if "!=" in piece else "<>"
            dimension, value = piece.split(sep, 1)
            mode = "exclude"
        elif "=" in piece:
            dimension, value = piece.split("=", 1)
            if dimension.rstrip().endswith("!"):
                dimension = dimension.rstrip()[:-1]
                mode = "exclude"
        elif current_dimension:
            dimension = current_dimension
            value = piece
            mode = current_mode
        else:
            return None
        dimension = dimension.strip()
        value = value.strip().strip(chr(39) + chr(34))
        current_dimension = dimension
        current_mode = mode
        if not dimension or not value:
            return None
        if dimension not in known:
            parsed.append((dimension, value, "catalog"))
            continue
        allowed = _allowed_filter_values(policy, dimension)
        if allowed and value.lower() not in allowed:
            return None
        parsed.append((dimension, value, mode))
    return parsed


def _row_filters(filters):
    return [item for item in filters or [] if len(item) < 3 or item[2] != "catalog"]


def _catalog_selection_filters(filters):
    return [item for item in filters or [] if len(item) >= 3 and item[2] == "catalog"]


def scope_columns(policy: dict) -> set[str]:
    return {str(key) for key in (policy.get("scope_columns") or {})}


def _filters_out_of_scope(filters, policy, role) -> bool:
    allowed = role_scope(policy, role)
    if not allowed:
        return False
    for item in filters or []:
        dimension, value = item[0], item[1]
        mode = item[2] if len(item) > 2 else "include"
        if mode == "exclude":
            continue
        permitted = {entry.lower() for entry in allowed.get(dimension) or []}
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
    if period == "catalog selection":
        reading["period"] = str(policy.get("default_period") or "default")
        period = str(reading.get("period") or "").strip().lower()
    if period == "unclear":
        return _result("ASK", "ambiguous", "Please clarify the period.")
    if period == "other":
        return _result("STOP", "missing_data", "That period is not the approved period for this metric.")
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





def _apply_typed_filters(outcome: dict, filters) -> dict:
    if outcome.get("decision") != "EXPLORATORY":
        return outcome
    payload = outcome.get("exploratory") or {}
    rows = list(payload.get("rows") or [])
    kept = []
    for row in rows:
        drop = False
        for item in filters or []:
            dimension, value = item[0], item[1]
            mode = item[2] if len(item) > 2 else "include"
            if dimension not in row or row.get(dimension) in (None, ""):
                return _result("STOP", "missing_data", "The filter column is not in the returned rows, so the filter cannot be checked.")
            actual = str(row.get(dimension)).lower()
            if mode == "exclude" and actual == value.lower():
                drop = True
            if mode == "include" and actual != value.lower():
                # include is a set: keep if any include value matches this dimension
                includes = [entry[1].lower() for entry in filters if entry[0] == dimension and (len(entry) < 3 or entry[2] == "include")]
                if includes and actual not in includes:
                    drop = True
        if not drop:
            kept.append(row)
    payload = dict(payload)
    payload["rows"] = kept
    outcome = dict(outcome)
    outcome["exploratory"] = payload
    return outcome

def _filter_outcome(runtime, policy, prompt, source_queries, role, filters) -> dict:
    supported = {str(item) for item in policy.get("supported_filters") or []}
    if filters and all(item[0] in supported for item in filters):
        return _result("STOP", "unsupported_metric", "The approved template cannot apply that filter.")
    dimension = next((item for item in policy.get("dimensions") or [] if str(item.get("id")) == filters[0][0]), None)
    if not dimension:
        return _result("STOP", "unsupported_metric", "That filter is not supported by an approved template.")
    return _breakdown_outcome(runtime, policy, prompt, "", source_queries, role, dimension)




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
    breakdown_id = str(reading.get("breakdown") or "")
    if breakdown_id or "breakdown" in (reading.get("operations") or []):
        dimension = next((item for item in policy.get("dimensions") or [] if str(item.get("id")) == breakdown_id), None)
        if not dimension:
            return _result("STOP", "unsupported_metric", "That breakdown dimension is not defined. No total is substituted.")
        return _breakdown_outcome(runtime, policy, prompt, answer_text, source_queries, role, dimension)
    if reading.get("request_kind") == "exploratory" or reading.get("items_included") or source_queries:
        return _rerun_exploratory(runtime, policy, prompt, answer_text, source_queries, None, role)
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
    order = {subject_id: index for index, subject_id in enumerate(wanted)}
    rows = sorted(rows, key=lambda row: order.get(str(row.get(key) or ""), len(order)))
    denial = check_executed(sql, rows, role, True)
    if denial:
        return _result("DENIED", "denied", f"Role '{role}' is not authorized for that result.", metric_id)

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
