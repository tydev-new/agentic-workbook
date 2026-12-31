"""Shared access rulebook for V1.

Access comes only from the copied V2 access_policy.json and breakdown_policy.json.
The SQL and row checks are the V2 guard. Question text is not used.
"""

from __future__ import annotations

import json
from pathlib import Path

from agent.v1_sql_guard import check_rows_access, check_sql_access

ROOT = Path(__file__).resolve().parents[1]
ACCESS_PATH = ROOT / "context" / "shared" / "access_policy.json"
BREAKDOWN_PATH = ROOT / "context" / "shared" / "breakdown_policy.json"

class AccessPolicy:
    """Declarations from access_policy.json for one dataset, plus the one breakdown setting."""

    def __init__(self, decl: dict, breakdown_classification: str = "exploratory") -> None:
        self.decl = decl
        self.breakdown_classification = breakdown_classification if breakdown_classification in ("exploratory", "official") else "exploratory"
        self.schema = {
            t.lower(): {c.lower(): str(kind).lower() for c, kind in cols.items()}
            for t, cols in (decl.get("tables") or {}).items()
        }
        self.roles = decl.get("roles") or {}
        self.derived = decl.get("derivedMeasures") or {}
        self.metrics = decl.get("officialMetrics") or {}
        self.dimensions = decl.get("breakdownDimensions") or {}
        self.setting = decl.get("breakdownSetting") or {}

    def kind(self, col: str) -> str:
        t, c = col.split(".", 1)
        return (self.schema.get(t) or {}).get(c, "unknown")

    def dimension_status(self, dim_id: str, metric: str) -> str:
        d = self.dimensions.get(dim_id) or {}
        status = "none"
        if metric in (d.get("officialFor") or []):
            status = "official"
        elif metric in (d.get("exploratoryFor") or []):
            status = "exploratory"
        elif metric in (d.get("unsupportedFor") or []):
            status = "unsupported"
        if (
            status == "exploratory"
            and self.breakdown_classification == "official"
            and dim_id in (self.setting.get("dimensions") or [])
            and metric in (self.setting.get("metrics") or [])
        ):
            status = "official"
        return status


_CACHE = {}


def _breakdown_classification() -> str:
    try:
        raw = json.loads(BREAKDOWN_PATH.read_text(encoding="utf-8"))
        value = raw.get("breakdownClassification")
    except Exception:
        value = None
    if value not in ("exploratory", "official"):
        value = "exploratory"
    return value


def load_access_policy(dataset: str = "grocery"):
    key = (dataset, _breakdown_classification())
    if key in _CACHE:
        return _CACHE[key]
    raw = json.loads(ACCESS_PATH.read_text(encoding="utf-8"))
    decl = (raw.get("datasets") or {}).get(dataset)
    if not isinstance(decl, dict):
        _CACHE[key] = None
        return None
    policy = AccessPolicy(decl, key[1])
    _CACHE[key] = policy
    return policy


def access_role(role: str) -> dict | None:
    policy = load_access_policy()
    if policy is None:
        return None
    decl = (policy.roles or {}).get(str(role or "").strip().lower())
    return decl if isinstance(decl, dict) else None


def role_may_official_metric(role: str, metric_id: str) -> bool:
    policy = load_access_policy()
    decl = access_role(role)
    if policy is None or decl is None or not decl.get("official"):
        return False
    spec = (policy.metrics or {}).get(metric_id) or {}
    roles = {str(item).strip().lower() for item in spec.get("roles") or []}
    return str(role or "").strip().lower() in roles


def check_executed(sql: str, rows, role: str, official_result: bool) -> str:
    """Return a denial reason, or empty when the executed SQL and rows are allowed."""
    policy = load_access_policy()
    if policy is None:
        return "no access policy for this dataset"
    allowed, reason, _trace = check_sql_access(sql or "", role, policy, official_result)
    if not allowed:
        return reason or "denied"
    ok, row_reason = check_rows_access(list(rows or []), role, policy)
    if not ok:
        return row_reason or "denied"
    return ""


def dimension_status(dimension: str, metric: str) -> str:
    policy = load_access_policy()
    if policy is None:
        return "unsupported"
    dim = "sku" if dimension == "product" else dimension
    return policy.dimension_status(dim, metric)


def strip_unallowed_returned_columns(rows, role: str):
    """Drop returned measure columns this role cannot read when they were not authorized."""
    policy = load_access_policy()
    decl = access_role(role)
    if policy is None or decl is None:
        return []
    allowed = {str(item).split(".")[-1].lower() for item in decl.get("exploratoryColumns") or []}
    derived = {str(item).lower() for item in decl.get("exploratoryDerived") or []}
    if "gross_margin" in derived:
        allowed.update({"gross_margin", "gross_margin_percent"})
    measure_names = {
        col.lower()
        for cols in (policy.schema or {}).values()
        for col, kind in cols.items()
        if str(kind).lower() == "measure"
    }
    measure_names.update({"gross_margin", "gross_margin_percent", "sales_lift", "promo_sales", "baseline_sales"})
    # Official metric outputs built only from allowed measures stay visible.
    if "net_sales" in allowed:
        allowed.update({"sales_lift", "promo_sales", "baseline_sales"})
    cleaned = []
    for row in rows or []:
        if not isinstance(row, dict):
            cleaned.append(row)
            continue
        kept = {}
        for key, value in row.items():
            name = str(key).lower()
            if name in measure_names and name not in allowed:
                continue
            kept[key] = value
        cleaned.append(kept)
    return cleaned
