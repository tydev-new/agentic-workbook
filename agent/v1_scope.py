"""Prove role scope from the question, recorded SQL, and result rows.

A scoped role is denied when the question names an out of scope value,
when the query has no scope filter, or when scope cannot be proven from
the recorded SQL and rows.
"""

from __future__ import annotations

import re


def role_scope(policy: dict, role: str) -> dict:
    perms = (policy.get("role_permissions") or {}).get(role) or {}
    scope = perms.get("scope") or {}
    return {str(key): [str(item) for item in value] for key, value in scope.items() if value}


def scope_catalog(policy: dict) -> dict:
    configured = policy.get("scope_columns") or {}
    return {str(key): [str(item) for item in value] for key, value in configured.items()}


def named_scope_values(text: str, policy: dict) -> dict:
    found = {}
    blob = text or ""
    for column, values in scope_catalog(policy).items():
        hits = []
        for value in values:
            if value and re.search(r"\b" + re.escape(value) + r"\b", blob, flags=re.I):
                hits.append(value)
        if hits:
            found[column] = hits
    return found


def question_out_of_scope(text: str, policy: dict, role: str) -> bool:
    allowed = role_scope(policy, role)
    if not allowed:
        return False
    named = named_scope_values(text, policy)
    for column, values in named.items():
        permitted = {item.lower() for item in allowed.get(column) or []}
        if not permitted:
            continue
        if any(value.lower() not in permitted for value in values):
            return True
    return False


def _sql_filters(sql: str, column: str) -> list[str]:
    text = sql or ""
    values = []
    patterns = [
        rf"""{re.escape(column)}\s*=\s*'([^']+)'""",
        rf"""{re.escape(column)}\s*=\s*"([^"]+)\"""",
        rf"""{re.escape(column)}\s+in\s*\(([^)]+)\)""",
    ]
    for pattern in patterns:
        for match in re.findall(pattern, text, flags=re.I):
            if "," in match or "'" in match or '"' in match:
                values.extend(re.findall(r"""['"]([^'"]+)['"]""", match))
            else:
                values.append(match)
    return values


def prove_result_scope(sql: str, rows: list[dict], policy: dict, role: str) -> tuple[bool, str]:
    """Return whether the recorded query and rows stay inside role scope."""
    allowed = role_scope(policy, role)
    if not allowed:
        return True, ""
    blob = sql or ""
    for column, permitted_list in allowed.items():
        permitted = {item.lower() for item in permitted_list}
        filters = _sql_filters(blob, column)
        if not filters:
            return False, f"Role scope for {column} is not proven by the recorded query."
        if any(value.lower() not in permitted for value in filters):
            return False, f"The recorded query is outside the role scope for {column}."
        for row in rows or []:
            if column in row and row.get(column) not in (None, ""):
                if str(row.get(column)).lower() not in permitted:
                    return False, f"A returned row is outside the role scope for {column}."
        mentioned = named_scope_values(blob, policy).get(column) or []
        if any(value.lower() not in permitted for value in mentioned):
            return False, f"The recorded query names an out of scope {column}."
    return True, ""


def restricted_output_columns(sql: str, policy: dict, role: str) -> list[str]:
    perms = (policy.get("role_permissions") or {}).get(role) or {}
    allowed = {str(item).lower() for item in perms.get("columns") or []}
    allowed.update(str(item).lower() for item in perms.get("metrics") or [])
    if perms.get("official"):
        return []
    select = re.search(r"select\s+(.*?)\s+from\s", sql or "", flags=re.I | re.S)
    if not select:
        return ["unknown"]
    columns = []
    for part in select.group(1).split(","):
        token = re.sub(r".*\bas\b\s+", "", part, flags=re.I)
        token = re.sub(r"[^A-Za-z0-9_]", "", token.split(".")[-1])
        if token:
            columns.append(token.lower())
    blocked = []
    known = set()
    for column in policy.get("unofficial_columns") or []:
        known.add(str(column.get("id") or "").lower())
    for metric_id, spec in (policy.get("metrics") or {}).items():
        known.add(metric_id.lower())
        known.add(str(spec.get("value_column") or "").lower())
        if spec.get("restricted"):
            known.add(metric_id.lower())
    for column in columns:
        if column in {"", "*"}:
            blocked.append(column or "unknown")
        elif column in known and allowed and column not in allowed:
            blocked.append(column)
    return blocked
