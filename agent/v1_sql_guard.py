"""Backward-compatible re-export of the shared SQL and row access guard."""

from agent.sql_guard import (
    _ARN_TABLE_RE,
    _READONLY_ROOTS,
    _SQL_DIALECT,
    check_rows_access,
    check_sql_access,
    normalize_table_refs,
    scope_literals_within,
    trace_sql,
)

__all__ = [
    "_ARN_TABLE_RE",
    "_READONLY_ROOTS",
    "_SQL_DIALECT",
    "check_rows_access",
    "check_sql_access",
    "normalize_table_refs",
    "scope_literals_within",
    "trace_sql",
]
