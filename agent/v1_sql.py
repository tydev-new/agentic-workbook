"""SQL template matching for the V1 Policy Checker.

The checker compares recorded AWS Context SQL with approved verified query
templates. Matching is structural: identifiers, whitespace, table ARNs, and
bound subject ids are normalized. The engine does not parse a dialect and
does not contain dataset vocabulary.
"""

from __future__ import annotations

import re

ARN_RE = re.compile(
    r'"?arn:aws:glue:[^:]+:[^:]+:table/([^/"\s]+)/([^/"\s]+)"?',
    re.I,
)
PLACEHOLDER_ARN_RE = re.compile(
    r'"?arn:aws:glue:<REGION>:<ACCOUNT_ID>:table/<GLUE_DATABASE>/([^/"\s]+)"?',
    re.I,
)
WRITE_RE = re.compile(
    r"\b(?:insert|update|delete|drop|alter|create|merge|truncate|grant|revoke)\b",
    re.I,
)


def bind_placeholders(sql: str, account: str = "", region: str = "", database: str = "") -> str:
    """Fill account, region, and database placeholders when values are known."""
    text = sql or ""
    if account:
        text = text.replace("<ACCOUNT_ID>", account)
    if region:
        text = text.replace("<REGION>", region)
    if database:
        text = text.replace("<GLUE_DATABASE>", database)
    return text


def table_ref(table: str, account: str = "", region: str = "", database: str = "") -> str:
    region_part = region or "<REGION>"
    account_part = account or "<ACCOUNT_ID>"
    database_part = database or "<GLUE_DATABASE>"
    return f'"arn:aws:glue:{region_part}:{account_part}:table/{database_part}/{table}"'


def normalize_sql(sql: str, subject_ids: list[str] | None = None, id_pattern: str = "") -> str:
    """Return a comparable form of one statement."""
    text = sql or ""
    text = PLACEHOLDER_ARN_RE.sub(lambda match: match.group(1), text)
    text = ARN_RE.sub(lambda match: match.group(2), text)
    text = re.sub(r'"([A-Za-z_][A-Za-z0-9_]*)"', r"\1", text)
    text = re.sub(r"\s+", " ", text).strip().rstrip(";").lower()
    text = re.sub(r"\(\s+", "(", text)
    text = re.sub(r"\s+\)", ")", text)
    ids = [item for item in (subject_ids or []) if item]
    if id_pattern:
        text = re.sub(id_pattern, "<subject_id>", text, flags=re.I)
    for subject_id in ids:
        text = re.sub(re.escape(subject_id.lower()), "<subject_id>", text)
    text = text.replace("'<subject_id>'", "<subject_id>")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def strip_subject_filter(sql: str, equals_sql: str, column_sql: str) -> str:
    """Remove a bound subject predicate so multi subject runs can match."""
    text = sql or ""
    variants = [equals_sql]
    if equals_sql:
        variants.append(equals_sql.replace('"', ""))
    for item in variants:
        if not item:
            continue
        text = re.sub(re.escape(item), "1=1", text, flags=re.I)
        text = re.sub(r"\s+and\s+" + re.escape(item), "", text, flags=re.I)
        text = re.sub(re.escape(item) + r"\s+and\s+", "", text, flags=re.I)
    if column_sql:
        bare = column_sql.replace('"', "")
        for column in {column_sql, bare}:
            text = re.sub(
                re.escape(column) + r"\s+in\s*\([^)]+\)",
                "1=1",
                text,
                flags=re.I,
            )
            text = re.sub(
                re.escape(column) + r"\s*=\s*'[^']+'",
                "1=1",
                text,
                flags=re.I,
            )
    text = re.sub(r"\s+and\s+1=1", "", text, flags=re.I)
    text = re.sub(r"1=1\s+and\s+", "", text, flags=re.I)
    text = re.sub(r"where\s+1=1\s+and\s+", "where ", text, flags=re.I)
    text = re.sub(r"where\s+1=1\b", "", text, flags=re.I)
    return text


def strip_order_by(sql: str) -> str:
    return re.sub(r"\s+order\s+by\s+.+$", "", sql or "", flags=re.I).strip()


def template_signatures(template_sql: str, policy: dict) -> set[str]:
    """Approved signatures for one template, including a removed subject filter."""
    subject = policy.get("subject_filter") or {}
    equals_sql = str(subject.get("equals_sql") or "")
    column_sql = str(subject.get("column_sql") or "")
    id_pattern = str((policy.get("subjects") or {}).get("id_pattern") or "")
    catalog_ids = [str(item.get("id") or "") for item in (policy.get("subjects") or {}).get("catalog") or []]
    forms = [
        template_sql,
        strip_subject_filter(template_sql, equals_sql, column_sql),
        strip_order_by(template_sql),
        strip_order_by(strip_subject_filter(template_sql, equals_sql, column_sql)),
    ]
    signatures = set()
    for form in forms:
        signatures.add(normalize_sql(form, catalog_ids, id_pattern))
        signatures.add(normalize_sql(strip_order_by(form), catalog_ids, id_pattern))
    return {item for item in signatures if item}


def match_template(sql: str, templates: dict, policy: dict) -> str | None:
    """Return the template id when recorded SQL matches an approved template."""
    catalog_ids = [str(item.get("id") or "") for item in (policy.get("subjects") or {}).get("catalog") or []]
    id_pattern = str((policy.get("subjects") or {}).get("id_pattern") or "")
    subject = policy.get("subject_filter") or {}
    recorded = {
        normalize_sql(sql, catalog_ids, id_pattern),
        normalize_sql(strip_order_by(sql), catalog_ids, id_pattern),
        normalize_sql(
            strip_subject_filter(sql, str(subject.get("equals_sql") or ""), str(subject.get("column_sql") or "")),
            catalog_ids,
            id_pattern,
        ),
    }
    for template_id, spec in (templates or {}).items():
        signatures = template_signatures(str(spec.get("sql") or ""), policy)
        if recorded & signatures:
            return template_id
    return None


def is_read_only(sql: str) -> bool:
    text = (sql or "").strip()
    if not text or WRITE_RE.search(text):
        return False
    return bool(re.match(r"(?is)^select\b", text))


def bind_subject_sql(template_sql: str, subject_ids: list[str], policy: dict, all_ids: list[str]) -> str:
    """Bind one subject, a list of subjects, or every catalog subject."""
    subject = policy.get("subject_filter") or {}
    placeholder = str(subject.get("placeholder") or "<SUBJECT_ID>")
    equals_sql = str(subject.get("equals_sql") or "")
    column_sql = str(subject.get("column_sql") or "")
    sql = template_sql
    ids = [item for item in subject_ids if item]
    if not ids or (all_ids and set(ids) == set(all_ids)):
        return strip_subject_filter(sql, equals_sql, column_sql).replace(placeholder, "")
    if len(ids) == 1:
        return sql.replace(placeholder, ids[0])
    in_list = ", ".join("'" + item.replace("'", "''") + "'" for item in ids)
    replacement = f"{column_sql} IN ({in_list})" if column_sql else equals_sql
    if equals_sql and equals_sql in sql:
        return sql.replace(equals_sql, replacement)
    return sql.replace(placeholder, ids[0])


def parse_rows_text(text: str) -> list[dict]:
    """Parse a tab separated result block from an AWS Context summary."""
    lines = [line for line in (text or "").splitlines() if line and not re.match(r"^\(\d+ rows?\)$", line.strip())]
    if len(lines) < 2:
        return []
    header = lines[0].split("\t")
    rows = []
    for line in lines[1:]:
        values = line.split("\t")
        rows.append(dict(zip(header, values)))
    return rows
