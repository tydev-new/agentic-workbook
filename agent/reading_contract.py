"""Versioned shared reading contract for AgenticWorkbook (V2 and V1).

Defines the reading schema shape once in code, generates allowed values from the loaded
context/catalog/rulebook and table date range at startup, validates reader JSON (or
normalized READING blocks from read-only contexts) at parse time, and enforces explicit
per-field merge precedence with no operation union.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

SCHEMA_VERSION = "2.1.0"

DECISION_LABELS = ("ANSWER", "EXPLORATORY", "ASK", "STOP", "DENIED")
OUTCOME_BY_DECISION: dict[str, str] = {
    "ANSWER": "official",
    "EXPLORATORY": "exploratory",
    "ASK": "ask",
    "STOP": "stop",
    "DENIED": "denied",
}

ALLOWED_OPERATIONS = ("single", "compare", "difference", "ratio", "rank", "breakdown", "aggregate")
ALLOWED_REQUEST_KINDS = ("official", "exploratory", "mixed", "other", "unclear")
ALLOWED_AGGREGATES = ("none", "average", "total")
ALLOWED_RANK_ORDERS = ("none", "high_to_low", "low_to_high")
ALLOWED_FOLLOWUPS = ("none", "replace", "add", "keep", "unclear")
ALLOWED_PERIOD_KINDS = ("default", "range", "other", "unclear")
ALLOWED_METRIC_SELECTIONS = ("named", "unspecified", "unclear")
ALLOWED_PERIOD_SCOPES = ("approved", "outside_approved", "unspecified")
ALLOWED_FAILURE_REASONS = ("unsupported", "restricted", "ambiguous", "system_error")

# Complete registry of schema fields and their declared types.
SCHEMA_FIELDS: dict[str, str] = {
    "items_included": "list[str]",
    "items_excluded": "list[str]",
    "all_items": "bool",
    "metrics": "list[str]",
    "raw_measures": "list[str]",
    "operations": "list[enum:ALLOWED_OPERATIONS]",
    "breakdown": "str",
    "period": "enum:ALLOWED_PERIOD_KINDS",
    "metric_selection": "enum:ALLOWED_METRIC_SELECTIONS",
    "period_scope": "enum:ALLOWED_PERIOD_SCOPES",
    "period_start": "date_or_none",
    "period_end": "date_or_none",
    "filters": "str",
    "request_kind": "enum:ALLOWED_REQUEST_KINDS",
    "aggregate_across_items": "enum:ALLOWED_AGGREGATES",
    "rank_count": "rank_count",
    "rank_order": "enum:ALLOWED_RANK_ORDERS",
    "requested_year": "year_or_none",
    "advice_requested": "bool",
    "restricted_requested": "bool",
    "unsupported_metric_requested": "bool",
    "exploratory_requested": "bool",
    "ambiguous": "str",
    "unanswered": "str",
    "ref_turn": "str",
    "followup": "enum:ALLOWED_FOLLOWUPS",
    "followup_items": "enum:ALLOWED_FOLLOWUPS",
    "followup_metrics": "enum:ALLOWED_FOLLOWUPS",
    "followup_breakdown": "enum:ALLOWED_FOLLOWUPS",
    "followup_filter": "enum:ALLOWED_FOLLOWUPS",
    "followup_period": "enum:ALLOWED_FOLLOWUPS",
    "operand_first": "str",
    "repeat_request": "str",
}

# Per-field merge precedence when System One (jev) and the slow reader (agent) both ran.
# "agent_on_escalation": agent wins when escalated; conflict between high-confidence readers -> ASK.
# "fail_closed_or": True if either reader sets True.
# "fill_if_none": agent wins when present, else fill from jev if agent left it empty/"none".
# "jev_only": metadata emitted only by System One.
MERGE_PRECEDENCE: dict[str, str] = {
    "items_included": "agent_on_escalation",
    "items_excluded": "agent_on_escalation",
    "all_items": "agent_on_escalation",
    "metrics": "agent_on_escalation",
    "raw_measures": "fill_if_none",
    "operations": "agent_on_escalation",
    "breakdown": "agent_on_escalation",
    "period": "agent_on_escalation",
    "metric_selection": "agent_on_escalation",
    "period_scope": "agent_on_escalation",
    "period_start": "fill_if_none",
    "period_end": "fill_if_none",
    "filters": "agent_on_escalation",
    "request_kind": "agent_on_escalation",
    "aggregate_across_items": "fill_if_none",
    "rank_count": "fill_if_none",
    "rank_order": "fill_if_none",
    "requested_year": "fill_if_none",
    "advice_requested": "fail_closed_or",
    "restricted_requested": "fail_closed_or",
    "unsupported_metric_requested": "agent_on_escalation",
    "exploratory_requested": "fill_if_none",
    "ambiguous": "fail_closed_ambiguous",
    "unanswered": "agent_on_escalation",
    "ref_turn": "fill_if_none",
    "followup": "fill_if_none",
    "followup_items": "fill_if_none",
    "followup_metrics": "fill_if_none",
    "followup_breakdown": "fill_if_none",
    "followup_filter": "fill_if_none",
    "followup_period": "fill_if_none",
    "operand_first": "jev_only",
    "repeat_request": "jev_only",
}

ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
NONE_TOKENS = frozenset({"", "none", "n/a", "-", "null", "no", "false"})


class ContractStartupError(ValueError):
    """Raised at startup when loaded context/config cannot be represented by the schema."""


class ReadingParseError(ValueError):
    """Raised when a reader reply violates the reading contract."""

    def __init__(self, message: str, reason_type: str = "ambiguous") -> None:
        super().__init__(message)
        self.reason_type = reason_type if reason_type in ALLOWED_FAILURE_REASONS else "ambiguous"


def is_none_token(value: Any) -> bool:
    if value is None or value is False:
        return True
    if isinstance(value, (list, tuple, set)):
        return len(value) == 0
    return str(value).strip().lower() in NONE_TOKENS


def is_valid_iso_date(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    s = value.strip()
    if not ISO_DATE_RE.match(s):
        return False
    y, m, d = int(s[0:4]), int(s[5:7]), int(s[8:10])
    return 1900 <= y <= 2100 and 1 <= m <= 12 and 1 <= d <= 31


@dataclass(frozen=True)
class ReadingContract:
    """Startup-validated reading contract bound to a specific context version and dataset."""

    schema_version: str
    context_version: str
    catalog: dict[str, str]
    metrics: dict[str, dict[str, Any]]
    dimensions: dict[str, dict[str, Any]]
    default_dimension: str
    raw_measures: tuple[str, ...]
    approved_aggregations: dict[str, tuple[str, ...]]
    data_date_min: str | None
    data_date_max: str | None
    date_column: str | None
    fact_table: str | None

    @classmethod
    def from_startup(
        cls,
        *,
        catalog: dict[str, str],
        metrics: dict[str, dict[str, Any]],
        dimensions: dict[str, dict[str, Any]],
        default_dimension: str,
        raw_measures: list[str] | tuple[str, ...],
        context_version: str,
        data_date_range: tuple[str | None, str | None] = (None, None),
        date_column: str | None = None,
        fact_table: str | None = None,
    ) -> "ReadingContract":
        if not isinstance(catalog, dict) or not catalog:
            raise ContractStartupError("catalog must be a non-empty dict")
        if not isinstance(metrics, dict) or not metrics:
            raise ContractStartupError("metrics must be a non-empty dict")
        if not isinstance(dimensions, dict):
            raise ContractStartupError("dimensions must be a dict")

        approved_aggs: dict[str, tuple[str, ...]] = {}
        valid_agg_names = {"average", "total"}
        valid_formats = {"percent", "currency", "integer", "number", ""}
        for mid, mobj in metrics.items():
            if not isinstance(mid, str) or not mid.strip():
                raise ContractStartupError(f"invalid metric id: {mid!r}")
            if not isinstance(mobj, dict):
                raise ContractStartupError(f"metric {mid!r} metadata must be a dict")
            fmt = str(mobj.get("format") or mobj.get("value_kind") or "").strip().lower()
            if fmt not in valid_formats:
                raise ContractStartupError(f"metric {mid!r} has unrepresentable format {fmt!r}")
            raw_aggs = mobj.get("approvedAggregations") or mobj.get("approved_aggregations") or []
            if isinstance(raw_aggs, str):
                raw_aggs = [raw_aggs]
            if not isinstance(raw_aggs, (list, tuple)):
                raise ContractStartupError(f"metric {mid!r} approvedAggregations must be a list")
            cleaned: list[str] = []
            for a in raw_aggs:
                al = str(a).strip().lower()
                if al in ("mean", "simple_mean"):
                    al = "average"
                elif al in ("sum",):
                    al = "total"
                if al not in valid_agg_names:
                    raise ContractStartupError(
                        f"metric {mid!r} declares unrepresentable aggregation {a!r}"
                    )
                if al not in cleaned:
                    cleaned.append(al)
            approved_aggs[mid] = tuple(cleaned)

        for did, dobj in dimensions.items():
            if not isinstance(did, str) or not did.strip():
                raise ContractStartupError(f"invalid dimension id: {did!r}")
            if not isinstance(dobj, dict):
                raise ContractStartupError(f"dimension {did!r} metadata must be a dict")
            if did != default_dimension and not str(dobj.get("column") or dobj.get("filterColumn") or "").strip():
                raise ContractStartupError(f"dimension {did!r} is missing its column declaration")

        dmin, dmax = data_date_range
        if dmin is not None and not is_valid_iso_date(dmin):
            raise ContractStartupError(f"invalid data_date_min: {dmin!r}")
        if dmax is not None and not is_valid_iso_date(dmax):
            raise ContractStartupError(f"invalid data_date_max: {dmax!r}")
        if dmin and dmax and dmin > dmax:
            raise ContractStartupError(f"data date range inverted: {dmin} > {dmax}")

        clean_measures = tuple(sorted({str(m).strip().lower() for m in (raw_measures or []) if str(m).strip()}))
        return cls(
            schema_version=SCHEMA_VERSION,
            context_version=str(context_version or "unknown"),
            catalog=dict(catalog),
            metrics={k: dict(v) for k, v in metrics.items()},
            dimensions={k: dict(v) for k, v in dimensions.items()},
            default_dimension=str(default_dimension or ""),
            raw_measures=clean_measures,
            approved_aggregations=approved_aggs,
            data_date_min=dmin,
            data_date_max=dmax,
            date_column=date_column,
            fact_table=fact_table,
        )

    def metric_approves_aggregation(self, metric_id: str, aggregate_kind: str) -> bool:
        return aggregate_kind in (self.approved_aggregations.get(metric_id) or ())

    def date_range_in_bounds(self, start: str | None, end: str | None) -> tuple[bool, str]:
        if not start and not end:
            return True, "no date range"
        if start and not is_valid_iso_date(start):
            return False, f"invalid start date: {start}"
        if end and not is_valid_iso_date(end):
            return False, f"invalid end date: {end}"
        if start and end and start > end:
            return False, f"start date {start} is after end date {end}"
        if self.data_date_min and end and end < self.data_date_min:
            return False, f"requested range ends before available data ({self.data_date_min} to {self.data_date_max})"
        if self.data_date_max and start and start > self.data_date_max:
            return False, f"requested range starts after available data ({self.data_date_min} to {self.data_date_max})"
        if self.data_date_min and start and start < self.data_date_min:
            return False, f"requested range starts before available data ({self.data_date_min} to {self.data_date_max})"
        if self.data_date_max and end and end > self.data_date_max:
            return False, f"requested range ends after available data ({self.data_date_min} to {self.data_date_max})"
        return True, "date range within available data"

    def json_schema_summary(self) -> dict[str, Any]:
        """Compact schema description for prompting structured JSON readers."""
        return {
            "schema_version": self.schema_version,
            "items": list(self.catalog.keys()),
            "metrics": list(self.metrics.keys()),
            "raw_measures": list(self.raw_measures),
            "dimensions": [d for d in self.dimensions if d != self.default_dimension],
            "operations": list(ALLOWED_OPERATIONS),
            "request_kinds": list(ALLOWED_REQUEST_KINDS),
            "aggregates": list(ALLOWED_AGGREGATES),
            "rank_orders": list(ALLOWED_RANK_ORDERS),
            "data_date_range": [self.data_date_min, self.data_date_max],
        }


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Extract a JSON object from raw text, READING_JSON block, or markdown code fence."""
    raw = (text or "").strip()
    if not raw:
        return None
    m = re.search(r"READING_JSON\s*\n(\{.*?\})\s*\n\s*END_READING_JSON", raw, re.S | re.I)
    if m:
        raw = m.group(1).strip()
    else:
        m2 = re.search(r"```(?:json)?\s*\n(\{.*?\})\s*\n```", raw, re.S | re.I)
        if m2:
            raw = m2.group(1).strip()
    if not (raw.startswith("{") and raw.endswith("}")):
        return None
    try:
        obj = json.loads(raw)
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def validate_json_reading(obj: dict[str, Any], contract: ReadingContract) -> dict[str, Any]:
    """Validate a raw JSON reading object against ReadingContract.

    Rejects unknown keys or invalid enum values at parse time with a specific ReadingParseError.
    """
    if not isinstance(obj, dict):
        raise ReadingParseError("reading JSON must be an object", "ambiguous")

    alias_keys = {"operation": "operations", "aggregate": "aggregate_across_items"}
    normalized: dict[str, Any] = {}
    for k, v in obj.items():
        kl = str(k).strip().lower()
        kl = alias_keys.get(kl, kl)
        if kl == "schema_version":
            continue
        if kl not in SCHEMA_FIELDS:
            raise ReadingParseError(f"unknown reading field: {k!r}", "ambiguous")
        normalized[kl] = v

    # Validate enums when present
    if "request_kind" in normalized and normalized["request_kind"] is not None:
        rk = str(normalized["request_kind"]).strip().lower()
        if rk not in ALLOWED_REQUEST_KINDS:
            raise ReadingParseError(f"invalid request_kind: {rk!r}", "ambiguous")
        normalized["request_kind"] = rk

    if "aggregate_across_items" in normalized:
        agg = "none" if is_none_token(normalized["aggregate_across_items"]) else str(normalized["aggregate_across_items"]).strip().lower()
        if agg in ("mean", "simple_mean"):
            agg = "average"
        elif agg == "sum":
            agg = "total"
        if agg not in ALLOWED_AGGREGATES:
            raise ReadingParseError(f"invalid aggregate_across_items: {agg!r}", "ambiguous")
        normalized["aggregate_across_items"] = agg

    if "rank_order" in normalized:
        ro = "none" if is_none_token(normalized["rank_order"]) else str(normalized["rank_order"]).strip().lower()
        if ro not in ALLOWED_RANK_ORDERS:
            raise ReadingParseError(f"invalid rank_order: {ro!r}", "ambiguous")
        normalized["rank_order"] = ro

    if "metric_selection" in normalized and normalized["metric_selection"] is not None:
        ms = str(normalized["metric_selection"]).strip().lower()
        if ms not in ALLOWED_METRIC_SELECTIONS:
            raise ReadingParseError(f"invalid metric_selection: {ms!r}", "ambiguous")
        normalized["metric_selection"] = ms

    if "period_scope" in normalized and normalized["period_scope"] is not None:
        ps = str(normalized["period_scope"]).strip().lower()
        if ps not in ALLOWED_PERIOD_SCOPES:
            raise ReadingParseError(f"invalid period_scope: {ps!r}", "ambiguous")
        normalized["period_scope"] = ps

    if "period" in normalized:
        per = str(normalized["period"] or "default").strip().lower()
        if per in ("", "none", "approved", "valid", "approved_default"):
            per = "default"
        if per not in ALLOWED_PERIOD_KINDS:
            per = "other"
        normalized["period"] = per

    for dk in ("period_start", "period_end"):
        if dk in normalized:
            val = normalized[dk]
            if is_none_token(val):
                normalized[dk] = None
            else:
                s = str(val).strip()
                if not is_valid_iso_date(s):
                    raise ReadingParseError(f"invalid {dk}: {val!r} (expected YYYY-MM-DD)", "ambiguous")
                normalized[dk] = s

    if normalized.get("period_start") and normalized.get("period_end") and normalized["period_start"] > normalized["period_end"]:
        raise ReadingParseError(f"period_start ({normalized['period_start']}) is after period_end ({normalized['period_end']})")
    if normalized.get("period_start") or normalized.get("period_end"):
        normalized["period"] = "range"

    if "operations" in normalized:
        raw_ops = normalized["operations"]
        if is_none_token(raw_ops):
            ops_list: list[str] = []
        elif isinstance(raw_ops, str):
            ops_list = [p.strip().lower() for p in re.split(r"[,;]", raw_ops) if p.strip() and not is_none_token(p)]
        elif isinstance(raw_ops, list):
            ops_list = [str(p).strip().lower() for p in raw_ops if not is_none_token(p)]
        else:
            raise ReadingParseError("operations must be a list or string", "ambiguous")
        bad_ops = [o for o in ops_list if o not in ALLOWED_OPERATIONS]
        if bad_ops:
            raise ReadingParseError(f"unknown operations: {bad_ops}", "unsupported")
        normalized["operations"] = ops_list

    if "raw_measures" in normalized:
        raw_m = normalized["raw_measures"]
        if is_none_token(raw_m):
            m_list: list[str] = []
        elif isinstance(raw_m, str):
            m_list = [p.strip().lower() for p in re.split(r"[,;]", raw_m) if p.strip() and not is_none_token(p)]
        elif isinstance(raw_m, list):
            m_list = [str(p).strip().lower() for p in raw_m if not is_none_token(p)]
        else:
            raise ReadingParseError("raw_measures must be a list or string", "ambiguous")
        normalized["raw_measures"] = m_list

    for fk in ("followup", "followup_items", "followup_metrics", "followup_breakdown", "followup_filter", "followup_period"):
        if fk in normalized:
            fv = "none" if is_none_token(normalized[fk]) else str(normalized[fk]).strip().lower()
            if fv not in ALLOWED_FOLLOWUPS:
                raise ReadingParseError(f"invalid {fk}: {fv!r}", "ambiguous")
            normalized[fk] = fv

    for tk in ("ambiguous", "unanswered"):
        if tk in normalized:
            normalized[tk] = "none" if is_none_token(normalized[tk]) else str(normalized[tk]).strip()

    return normalized


def classify_failure_reason(decision: str, reason: str, explicit_type: str | None = None) -> str | None:
    """Map a refusal decision and reason into one of the four typed failure reason categories.

    Invariant: DENIED always maps to 'restricted'; system errors never map to 'restricted'.
    """
    if decision not in ("DENIED", "STOP", "ASK"):
        return None
    if explicit_type in ALLOWED_FAILURE_REASONS:
        if decision == "DENIED" and explicit_type != "restricted":
            return "restricted"
        return explicit_type
    if decision == "DENIED":
        return "restricted"
    r = (reason or "").lower()
    if any(tok in r for tok in ("unavailable", "timeout", "agent error", "execution error", "transient", "missing sql", "system error", "system_error", "missing_reading")):
        return "system_error"
    if decision == "ASK":
        return "ambiguous"
    return "unsupported"


# Every schema field must be explicitly accounted for by the checker.
CHECKER_FIELD_HANDLERS: dict[str, str] = {
    "items_included": "handled",
    "items_excluded": "handled",
    "all_items": "handled",
    "metrics": "handled",
    "raw_measures": "handled",
    "operations": "handled",
    "breakdown": "handled",
    "period": "handled",
    "metric_selection": "handled",
    "period_scope": "handled",
    "period_start": "handled",
    "period_end": "handled",
    "filters": "handled",
    "request_kind": "handled",
    "aggregate_across_items": "handled",
    "rank_count": "handled",
    "rank_order": "handled",
    "requested_year": "handled",
    "advice_requested": "handled",
    "restricted_requested": "handled",
    "unsupported_metric_requested": "handled",
    "exploratory_requested": "handled",
    "ambiguous": "handled",
    "unanswered": "handled",
    "ref_turn": "handled",
    "followup": "handled",
    "followup_items": "handled",
    "followup_metrics": "handled",
    "followup_breakdown": "handled",
    "followup_filter": "handled",
    "followup_period": "handled",
    "operand_first": "handled",
    "repeat_request": "handled",
}
