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
    qualified = rf"""(?:(?:"?[A-Za-z_][A-Za-z0-9_]*"?)\.)?"?{re.escape(column)}"?"""
    patterns = [
        rf"""{qualified}\s*=\s*'([^']+)'""",
        rf"""{qualified}\s*=\s*"([^"]+)\"""",
        rf"""{qualified}\s+in\s*\(([^)]+)\)""",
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


def is_catalog_lookup(sql: str, policy: dict) -> bool:
    subjects = policy.get("subjects") or {}
    allowed = {
        str(subjects.get("id_column") or "").lower(),
        str(subjects.get("name_column") or "").lower(),
    }
    allowed.discard("")
    select = re.search(r"select\s+(.*?)\s+from\s", sql or "", flags=re.I | re.S)
    if not select or not allowed:
        return False
    columns = []
    for part in select.group(1).split(","):
        token = re.sub(r".*\bas\b\s+", "", part, flags=re.I)
        token = re.sub(r"[^A-Za-z0-9_]", "", token.split(".")[-1])
        if token:
            columns.append(token.lower())
    if not columns and select.group(1).strip() == "*":
        tables = tables_from_sql(sql)
        joined = bool(re.search(r"\bjoin\b", sql or "", flags=re.I))
        return (not joined) and len(tables) == 1
    return bool(columns) and all(column in allowed for column in columns)


def tables_from_sql(sql: str) -> list[str]:
    text = sql or ""
    names = re.findall(r"table/[^/\"']+/([A-Za-z0-9_]+)", text, flags=re.I)
    names.extend(re.findall(r"\b(?:from|join)\s+\"?([A-Za-z_][A-Za-z0-9_]*)\"?", text, flags=re.I))
    found = []
    for name in names:
        if name.lower() in {"select", "where", "arn"}:
            continue
        if name not in found:
            found.append(name)
    return found


def prove_queries_scope(queries: list[dict], rows: list[dict], policy: dict, role: str) -> tuple[bool, str]:
    checked = False
    for item in queries or []:
        sql = str(item.get("sql") or "")
        if not sql or is_catalog_lookup(sql, policy):
            continue
        checked = True
        ok, why = prove_result_scope(sql, rows, policy, role)
        if not ok:
            return False, why
    if role_scope(policy, role) and not checked:
        return False, "Role scope is not proven by any recorded query."
    return True, ""


def _table_aliases(sql: str) -> list[tuple[str, str]]:
    found = []
    pattern = re.compile(
        r'\b(?:from|join)\s+(?:"([^"]+)"|([A-Za-z_][A-Za-z0-9_]*))(?:\s+(?:as\s+)?(?:"([^"]+)"|([A-Za-z_][A-Za-z0-9_]*)))?',
        flags=re.I,
    )
    reserved = {"where", "join", "on", "group", "order", "limit", "having", "inner", "left", "right", "full", "cross", "as"}
    for match in pattern.finditer(sql or ""):
        raw = match.group(1) or match.group(2) or ""
        table = raw.rstrip("/").split("/")[-1]
        alias = match.group(3) or match.group(4) or table
        if alias.lower() in reserved:
            alias = table
        if table:
            found.append((table.lower(), alias))
    return found


def _preferred_tables_for_column(policy: dict | None, column: str) -> set[str]:
    col_l = str(column or "").strip().lower()
    tables: set[str] = set()
    for dim in (policy or {}).get("dimensions") or []:
        if not isinstance(dim, dict):
            continue
        pref = str(dim.get("preferred_table") or dim.get("preferredTable") or "").strip().lower()
        if not pref:
            continue
        dim_cols = {str(dim.get("id") or "").strip().lower()}
        dim_cols.update(str(c).split(".")[-1].lower() for c in (dim.get("columns") or []))
        if col_l in dim_cols:
            tables.add(pref)
    return tables


def _scope_qualifier(sql: str, column: str, policy: dict | None = None) -> str:
    aliases = _table_aliases(sql)
    pref_tables = _preferred_tables_for_column(policy, column)
    preferred = [alias for table, alias in aliases if table in pref_tables] if pref_tables else []
    if preferred:
        return preferred[0]
    if len(aliases) == 1:
        return aliases[0][1]
    return ""


def _insert_before_tail(sql: str, clause: str) -> str:
    match = re.search(r"\b(group\s+by|order\s+by|limit|having)\b", sql, flags=re.I)
    if not match:
        return sql + clause
    return sql[: match.start()] + clause + " " + sql[match.start() :]


def _ensure_scope_column(sql: str, column: str, qualifier: str) -> str:
    select = re.search(r"select\s+(.*?)\s+from\s", sql, flags=re.I | re.S)
    if not select:
        return sql
    selected = select.group(1)
    if re.search(r"\b" + re.escape(column) + r"\b", selected, flags=re.I):
        return sql
    piece = f'"{qualifier}"."{column}"' if qualifier else f'"{column}"'
    sql = sql[: select.start(1)] + selected.rstrip() + ", " + piece + sql[select.end(1) :]
    group = re.search(r"\bgroup\s+by\b(.*?)(?=\border\s+by\b|\blimit\b|\bhaving\b|$)", sql, flags=re.I | re.S)
    if group and not re.search(r"\b" + re.escape(column) + r"\b", group.group(1), flags=re.I):
        sql = sql[: group.end(1)].rstrip() + ", " + piece + " " + sql[group.end(1) :]
    return sql


def apply_role_scope(sql: str, policy: dict, role: str) -> str:
    """Add the role's allowed scope values to an exploratory query."""
    text = (sql or "").rstrip().rstrip(";")
    allowed = role_scope(policy, role)
    if not text or not allowed:
        return text
    clauses = []
    for column, values in allowed.items():
        qualifier = _scope_qualifier(text, column, policy)
        text = _ensure_scope_column(text, column, qualifier)
        if _sql_filters(text, column):
            continue
        quoted = ", ".join("'" + value.replace("'", "''") + "'" for value in values)
        name = f'"{qualifier}"."{column}"' if qualifier else f'"{column}"'
        clauses.append(f"{name} IN ({quoted})")
    if not clauses:
        return text
    predicate = " AND ".join(clauses)
    if re.search(r"\bwhere\b", text, flags=re.I):
        return _insert_before_tail(text, " AND " + predicate)
    return _insert_before_tail(text, " WHERE " + predicate)


def rows_within_scope(rows: list[dict], policy: dict, role: str, sql: str = "") -> tuple[bool, str]:
    allowed = role_scope(policy, role)
    if not allowed:
        return True, ""
    for column, permitted_list in allowed.items():
        permitted = {item.lower() for item in permitted_list}
        if not rows:
            return False, f"Role scope for {column} cannot be verified from the returned rows."
        filters = _sql_filters(sql, column)
        proven_by_sql = bool(filters) and all(value.lower() in permitted for value in filters)
        for row in rows:
            if column not in row or row.get(column) in (None, ""):
                if proven_by_sql:
                    continue
                return False, f"A returned row does not show {column}, so scope cannot be verified."
            if str(row.get(column)).lower() not in permitted:
                return False, f"A returned row is outside the role scope for {column}."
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


def restricted_row_columns(rows: list[dict], policy: dict, role: str) -> list[str]:
    """Default deny restricted columns that appear in returned rows."""
    perms = (policy.get("role_permissions") or {}).get(role) or {}
    allowed = {str(item).lower() for item in perms.get("columns") or []}
    allowed.update(str(item).lower() for item in perms.get("metrics") or [])
    restricted = set()
    for metric_id, spec in (policy.get("metrics") or {}).items():
        if spec.get("restricted"):
            restricted.add(metric_id.lower())
            restricted.add(str(spec.get("value_column") or "").lower())
    for column in policy.get("restricted_columns") or []:
        restricted.add(str(column).lower())
    blocked = []
    for row in rows or []:
        for key in row:
            name = str(key).lower()
            if name in restricted and name not in allowed and name not in blocked:
                blocked.append(name)
    return blocked


def exploratory_protected_columns(policy: dict, role: str) -> set[str]:
    """Restricted exploratory metrics and their exclusive inputs for this role."""
    permissions = policy.get("role_permissions") or {}
    if not permissions:
        return set()
    perms = permissions.get(role) or {}
    allowed = {str(item).lower() for item in perms.get("columns") or []}
    metrics = policy.get("metrics") or {}

    public_inputs = set(allowed)
    for metric_id, spec in metrics.items():
        if not spec.get("restricted"):
            public_inputs.add(str(metric_id).lower())
            public_inputs.add(str(spec.get("value_column") or metric_id).lower())
            public_inputs.update(str(item).lower() for item in spec.get("required_inputs") or [])

    protected = set()
    granted = set(allowed)
    for metric_id, spec in metrics.items():
        if not spec.get("restricted"):
            continue
        names = {str(metric_id).lower(), str(spec.get("value_column") or metric_id).lower()}
        inputs = {str(item).lower() for item in spec.get("protected_inputs", spec.get("required_inputs")) or []}
        exclusive = inputs - set(allowed)
        if "protected_inputs" not in spec:
            exclusive -= public_inputs
        if names & allowed:
            granted.update(names | exclusive)
        else:
            derived_from = str(spec.get("derived_from") or "").strip().lower()
            derived_outputs = policy.get("derived_outputs") or {}
            if derived_from and derived_from in allowed:
                granted.update(names)
            elif any(str(dname).lower() in allowed and (names & {str(c).lower() for c in cols}) for dname, cols in derived_outputs.items()):
                granted.update(names)
        protected.update(names | exclusive)
    for column in policy.get("restricted_columns") or []:
        protected.add(str(column).lower())
    return {name for name in protected - granted if name}


def _token_present(text: str, names: set[str]) -> set[str]:
    cleaned = re.sub(r"'(?:''|[^'])*'", " ", text or "")
    tokens = {token.lower() for token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", cleaned)}
    return tokens & names


def guard_exploratory_measures(sql: str, rows: list[dict], policy: dict, role: str, reading: dict | None = None):
    """Block restricted measures; remove only columns added incidentally by a wildcard."""
    protected = exploratory_protected_columns(policy, role)
    if not protected:
        return list(rows or []), ""
    denial = f"Role '{role}' is not authorized for that column."
    requested = {str(item).lower() for item in (reading or {}).get("metrics") or []}
    if requested & protected:
        return [], denial
    if _token_present(sql or "", protected):
        return [], denial

    def nested_blocked(value) -> bool:
        if isinstance(value, dict):
            return any(str(key).lower() in protected or nested_blocked(item) for key, item in value.items())
        if isinstance(value, (list, tuple)):
            return any(nested_blocked(item) for item in value)
        return False

    data = list(rows or [])
    if any(nested_blocked(value) for row in data for value in row.values()):
        return [], denial
    found = {str(key).lower() for row in data for key in row} & protected
    if not found:
        return data, ""

    # SQL did not name a protected column, so these returned columns are incidental.
    cleaned_rows = [
        {key: value for key, value in row.items() if str(key).lower() not in protected}
        for row in data
    ]
    perms = (policy.get("role_permissions") or {}).get(role) or {}
    allowed = {str(item).lower() for item in perms.get("columns") or []}
    for metric_id, spec in (policy.get("metrics") or {}).items():
        if not spec.get("restricted"):
            official = {str(item).lower() for item in perms.get("metrics") or []}
            if perms.get("official") and (not official or str(metric_id).lower() in official):
                allowed.add(str(spec.get("value_column") or metric_id).lower())
    remaining = {str(key).lower() for row in cleaned_rows for key in row}
    if not (remaining & allowed):
        return [], denial
    return cleaned_rows, ""


def _dimension_columns(policy: dict | None) -> dict[str, set[str]]:
    mapping: dict[str, set[str]] = {}
    for item in (policy or {}).get("dimensions") or []:
        if not isinstance(item, dict):
            continue
        dim_id = str(item.get("id") or "").strip().lower()
        if not dim_id:
            continue
        cols = {dim_id}
        access_id = str(item.get("access_id") or "").strip().lower()
        if access_id:
            cols.add(access_id)
        for col in item.get("columns") or []:
            cols.add(str(col).split(".")[-1].lower())
        for col in item.get("extra_columns") or []:
            cols.add(str(col).lower())
        mapping[dim_id] = cols
    return mapping


def _dimension_allowed(dimension: dict, role: str) -> bool:
    roles = {str(item).strip().lower() for item in dimension.get("exploratory_roles") or []}
    roles.update(str(item).strip().lower() for item in dimension.get("official_roles") or [])
    return role in roles


def _split_top(text: str) -> list[str]:
    parts, depth, current = [], 0, ""
    for char in text:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if char == "," and depth == 0:
            parts.append(current)
            current = ""
        else:
            current += char
    if current.strip():
        parts.append(current)
    return parts


def _output_name(expr: str) -> str:
    text = expr.strip()
    alias = re.search(r'\bas\s+"?([A-Za-z_][A-Za-z0-9_]*)"?\s*$', text, flags=re.I)
    if alias:
        return alias.group(1).lower()
    token = re.sub(r"[^A-Za-z0-9_]", "", text.split(".")[-1])
    return token.lower()


def _has_aggregate(text: str) -> bool:
    return bool(re.search(r"\b(sum|count|avg|min|max)\s*\(", text, flags=re.I))


def disclosed_dimensions(sql: str, rows: list[dict], policy: dict) -> set[str]:
    """Dimensions shown by the executed SQL or the returned rows."""
    text = sql or ""
    names = set()
    grouped = set()
    outer = re.search(r"select\s+(.*?)\s+from\s", text, flags=re.I | re.S)
    group = re.search(r"\bgroup\s+by\b(.*?)(?=\border\s+by\b|\blimit\b|\bhaving\b|$)", text, flags=re.I | re.S)
    if group:
        for part in _split_top(group.group(1)):
            grouped.add(_output_name(part))
    if outer:
        pieces = _split_top(outer.group(1))
        aggregated = any(_has_aggregate(piece) for piece in pieces)
        for piece in pieces:
            name = _output_name(piece)
            if not _has_aggregate(piece) and (not aggregated or name in grouped or not group):
                names.add(name)
            elif not _has_aggregate(piece):
                names.add(name)
    names.update(grouped)
    for row in rows or []:
        names.update(str(key).lower() for key in row)
    found = set()
    for dimension, columns in _dimension_columns(policy).items():
        if names & columns:
            found.add(dimension)
    return found


def dimension_permission_block(sql: str, rows: list[dict], policy: dict, role: str) -> str:
    """Deny when the query or rows show a dimension this role may not see."""
    dimensions = {str(item.get("id")): item for item in policy.get("dimensions") or []}
    scope = role_scope(policy, role)
    for dimension in sorted(disclosed_dimensions(sql, rows, policy)):
        spec = dimensions.get(dimension)
        if spec is None or _dimension_allowed(spec, role):
            continue
        if dimension in scope:
            permitted = {value.lower() for value in scope.get(dimension) or []}
            values = {str(row.get(dimension)).lower() for row in rows or [] if row.get(dimension) not in (None, "")}
            if values and values <= permitted:
                continue
            filters = _sql_filters(sql, dimension)
            if not values and filters and all(value.lower() in permitted for value in filters):
                continue
        return f"Role '{role}' is not authorized for the {dimension} breakdown shown by this result."
    return ""
