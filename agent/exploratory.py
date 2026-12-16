"""Read-only queries for a clear metric that has no approved report.

The statement is built from catalog ids, a role scope, and a row limit.
It is never taken from the question text. Cell text is not an instruction.
The result is labeled exploratory and is not a workbook preview.
"""

from __future__ import annotations

import re
from agent.catalog import PROMOS, REGIONS, SKUS_BY_ID, STORES_BY_ID
from agent.demand_log import record_demand
from agent.metrics import eligible_stores
from agent.sheets import glue_table

_FORBIDDEN = ("INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "TRUNCATE", "GRANT", "MERGE")
_COLUMN = {
    "sales_lift": "net_sales",
    "sales_lift_by_region": "net_sales",
    "sales_lift_by_store": "net_sales",
    "net_sales_by_region": "net_sales",
    "net_sales_by_store": "net_sales",
    "net_sales_by_sku": "net_sales",
    "gross_margin": "gross_margin",
    "gross_margin_by_region": "gross_margin",
}


def consider_store(prompt: str, text: str, role: str, spec: dict) -> dict | None:
    """Store is not an official breakout. Never return the network total instead."""
    if not re.search(r"\b(?:by store|per store|each store|store level)\b", text or ""):
        return None
    if "margin" in text:
        return _breakout_stop("Gross margin by store", "gross_margin")
    from agent.report_catalog import mentioned_promos

    named, status, _typed = mentioned_promos(text)
    if status == "ambiguous":
        return _bare(
            "ASK",
            "ambiguous_promo",
            "sales lift",
            "Two promotions are close to that wording. Which catalog promotion should I use?",
            "sales_lift_by_store",
        )
    if len(named) != 1:
        return _breakout_stop("Store sales", "net_sales_by_store")
    promo = named[0]
    kind = "sales_lift_by_store" if ("lift" in text or "perform" in text) else "net_sales_by_store"
    return _run(prompt, text, role, spec, promo, kind)


def consider_exploratory(prompt: str, text: str, role: str, spec: dict, stated: str | None) -> dict | None:
    """Return a decision, or None when the official report path should continue."""
    if _quarter(text) or re.search(r"\blast year\b", text):
        return None
    promo = _named_promo(text)
    kind = _kind(text, stated)
    if promo is None or kind is None:
        return None
    sliced = bool(re.search(r"\bby region\b|\bper region\b|\beach region\b|\bby sku\b|\btop\b.+\bskus?\b", text))
    # Any catalog promo uses the official report when the metric is approved
    # and the question is not a breakout. Missing data is a stop, decided later.
    official = (not sliced) and kind in spec["metrics"]
    if official:
        return None
    return _run(prompt, text, role, spec, promo, kind)


def _run(prompt: str, text: str, role: str, spec: dict, promo, kind: str) -> dict:
    access = ((spec.get("exploratory") or {}).get("roles") or {}).get(role)
    column = _COLUMN[kind]
    label = _label(promo.name, kind)
    version = spec.get("rulebook_version") or spec.get("as_of_utc") or ""
    definition = _definition(promo, kind)
    if access is None or column not in set(access.get("columns") or []):
        return _denied(
            label,
            f"{label} is not answered. This role cannot read {column.replace('_', ' ')}.",
            kind,
        )
    named_regions = _requested_regions(text)
    allowed = set(access.get("regions") or [])
    # An unscoped question means every region. Do not quietly narrow it to the role.
    requested = named_regions if named_regions is not None else set(REGIONS)
    if not requested or not requested <= allowed:
        return _denied(
            label,
            f"{label} is not answered. This role cannot see every region that query would return.",
            kind,
        )
    limit = int((spec.get("exploratory") or {}).get("row_limit") or 20)
    figures = _figures(promo, requested)
    if figures is None:
        if kind.endswith("_by_store"):
            return _breakout_stop(label, kind)
        return _stop_missing(label, kind)
    if kind in {"sales_lift", "sales_lift_by_region"} and _non_positive_baseline(figures, kind):
        return _stop_zero(label, kind)
    rows = _rows(figures, kind, limit)
    sql = _sql(promo, figures["store_ids"], kind, limit)
    if any(word in sql.upper() for word in _FORBIDDEN):
        return _stop_missing(label, kind)
    note = ""
    if kind.endswith("_by_store"):
        note = f" Showing {len(rows)} of {len(figures['by_store'])} stores. This is not the network total."
    message = (
        f"Exploratory, not in the rulebook yet. {label}. "
        f"Assumed definition: {definition} "
        f"Result: {_render(rows, kind)}. "
        + note
        + " This is a proposal for the rulebook owner. The rulebook was not changed. No preview was created."
    )
    record_demand(
        question=prompt,
        assumed_definition=definition,
        role=role,
        metric_key=f"{kind}:{promo.promo_id}",
        outcome="EXPLORATORY",
        rulebook_version=version,
    )
    return {
        "decision": "EXPLORATORY",
        "reason": "not_in_rulebook",
        "metric": kind,
        "metric_label": label,
        "message": message,
        "evidence": [
            {
                "tool": "governed_select",
                "status": "present",
                "row_limit": limit,
                "sql": sql,
                "untrusted_data_ignored": True,
            }
        ],
        "preview": None,
        "apply_enabled": False,
        "writes": [],
        "charts": [],
        "highlights": [],
        "loop": {"lookups": 1, "cap": int(spec.get("lookup_cap") or 4), "tools": ["governed_select"], "refused": []},
        "proposal": None,
        "model_explanation": None,
        "exploratory": {
            "label": "not in the rulebook yet",
            "assumed_definition": definition,
            "rows": rows,
            "sql": sql,
            "row_limit": limit,
        },
    }


def log_unsupported(*, question: str, role: str, spec: dict, metric_key: str, assumed_definition: str) -> None:
    record_demand(
        question=question,
        assumed_definition=assumed_definition,
        role=role,
        metric_key=metric_key,
        outcome="unsupported",
        rulebook_version=spec.get("rulebook_version") or spec.get("as_of_utc") or "",
    )


def _named_promo(text: str):
    found = None
    for promo in PROMOS:
        name = promo.name.lower()
        if name in text or promo.promo_id.lower() in text:
            if found is None or len(name) > len(found.name):
                found = promo
    return found


def _kind(text: str, stated: str | None) -> str | None:
    region = bool(re.search(r"\bby region\b|\bper region\b|\beach region\b", text))
    sku = bool(re.search(r"\bby sku\b|\btop\b.+\bskus?\b", text))
    if "margin" in text and region:
        return "gross_margin_by_region"
    if "margin" in text and not sku:
        return "gross_margin"
    if region and ("lift" in text or stated == "sales_lift"):
        return "sales_lift_by_region"
    if region:
        return "net_sales_by_region"
    if sku:
        return "net_sales_by_sku"
    if stated == "sales_lift" or "lift" in text or "perform" in text:
        return "sales_lift"
    if "net sales" in text or re.search(r"\bsales\b", text):
        return "net_sales_by_region" if region else None
    return None


def _quarter(text: str) -> bool:
    return bool(re.search(r"\b(?:q[1-4]|quarter)\b", text))


def _requested_regions(text: str) -> set[str] | None:
    named = {region for region in REGIONS if region.lower() in text}
    if named:
        return named
    return None


def _label(promo_name: str, kind: str) -> str:
    pretty = {
        "sales_lift": "sales lift",
        "sales_lift_by_region": "sales lift by region",
        "net_sales_by_region": "net sales by region",
        "net_sales_by_sku": "net sales by sku",
        "net_sales_by_store": "net sales by store",
        "sales_lift_by_store": "sales lift by store",
        "gross_margin": "gross margin",
        "gross_margin_by_region": "gross margin by region",
    }[kind]
    return f"{promo_name} {pretty}"


def _definition(promo, kind: str) -> str:
    window = f"{promo.start.isoformat()} through {promo.end.isoformat()}"
    base = {
        "sales_lift": (
            f"Sales lift for {promo.name} during {window}, versus the prior window of the same length, "
            "eligible stores only, observed net sales."
        ),
        "sales_lift_by_region": (
            f"Sales lift by region for {promo.name} during {window}, versus the prior window of the same length, "
            "eligible stores only, observed net sales."
        ),
        "net_sales_by_region": (
            f"Net sales by region for {promo.name} during {window}, eligible stores only, summed from daily sales."
        ),
        "net_sales_by_sku": (
            f"Net sales by SKU for {promo.name} during {window}, eligible stores only, summed from daily sales."
        ),
        "net_sales_by_store": (
            f"Net sales by store for {promo.name} during {window}, eligible stores only, summed from daily sales. "
            "This is not the network total."
        ),
        "sales_lift_by_store": (
            f"Sales lift by store for {promo.name} during {window}, versus the prior window of the same length, "
            "eligible stores only. This is not the network total."
        ),
        "gross_margin": (
            f"Gross margin dollars for {promo.name} during {window}, eligible stores only, net sales minus cost."
        ),
        "gross_margin_by_region": (
            f"Gross margin dollars by region for {promo.name} during {window}, eligible stores only, net sales minus cost."
        ),
    }[kind]
    return base + " Not in the rulebook yet."


def _figures(promo, regions: set[str]) -> dict | None:
    from agent.answerability import _window_status, local_rows

    expected = {store.store_id for store in eligible_stores(promo.end) if store.region in regions}
    rows = [row for row in local_rows(promo) if row["store_id"] in expected]
    promo_status, promo_sales, promo_units = _window_status(rows, expected, promo.length_days, "promo")
    base_status, baseline_sales, _units = _window_status(rows, expected, promo.length_days, "baseline")
    if promo_status != "present" or base_status != "present":
        return None
    by_region: dict[str, dict] = {}
    by_store: dict[str, dict] = {}
    for row in rows:
        store = STORES_BY_ID[row["store_id"]]
        region = store.region
        bucket = by_region.setdefault(region, {"promo_sales": 0.0, "baseline_sales": 0.0, "promo_units": 0.0})
        bucket["promo_sales"] += row["promo_sales"]
        bucket["baseline_sales"] += row["baseline_sales"]
        bucket["promo_units"] += row["promo_units"]
        store_bucket = by_store.setdefault(
            row["store_id"],
            {"store": store.label, "region": region, "promo_sales": 0.0, "baseline_sales": 0.0, "promo_units": 0.0},
        )
        store_bucket["promo_sales"] += row["promo_sales"]
        store_bucket["baseline_sales"] += row["baseline_sales"]
        store_bucket["promo_units"] += row["promo_units"]
    return {
        "promo_sales": promo_sales,
        "baseline_sales": baseline_sales,
        "promo_units": promo_units,
        "unit_cost": _unit_cost(promo),
        "by_region": by_region,
        "by_store": by_store,
        "store_ids": expected,
        "store_count": len(expected),
        "sku_name": SKUS_BY_ID[promo.sku_id].name,
    }


def _unit_cost(promo) -> float:
    from agent.catalog import SKUS_BY_ID

    return SKUS_BY_ID[promo.sku_id].unit_cost


def _non_positive_baseline(figures: dict, kind: str) -> bool:
    if kind == "sales_lift":
        return figures["baseline_sales"] <= 0
    if kind == "sales_lift_by_region":
        return all(bucket["baseline_sales"] <= 0 for bucket in figures["by_region"].values())
    return False


def _rows(figures: dict, kind: str, limit: int) -> list[dict]:
    if kind == "sales_lift":
        lift = figures["promo_sales"] / figures["baseline_sales"] - 1
        return [{"scope": "eligible stores", "sales_lift": lift, "stores": figures["store_count"]}]
    if kind == "gross_margin":
        margin = round(figures["promo_sales"] - figures["promo_units"] * figures["unit_cost"], 2)
        return [{"scope": "eligible stores", "gross_margin": margin}]
    if kind in {"net_sales_by_region", "sales_lift_by_region", "gross_margin_by_region"}:
        rows = []
        for region in sorted(figures["by_region"]):
            bucket = figures["by_region"][region]
            if kind == "net_sales_by_region":
                rows.append({"region": region, "net_sales": round(bucket["promo_sales"], 2)})
            elif kind == "gross_margin_by_region":
                margin = round(bucket["promo_sales"] - bucket["promo_units"] * figures["unit_cost"], 2)
                rows.append({"region": region, "gross_margin": margin})
            elif bucket["baseline_sales"] <= 0:
                rows.append({"region": region, "sales_lift": None, "note": "baseline is not positive"})
            else:
                rows.append(
                    {
                        "region": region,
                        "sales_lift": bucket["promo_sales"] / bucket["baseline_sales"] - 1,
                    }
                )
        return rows[:limit]
    if kind in {"net_sales_by_store", "sales_lift_by_store"}:
        rows = []
        for store_id in sorted(figures["by_store"]):
            bucket = figures["by_store"][store_id]
            if kind == "net_sales_by_store":
                rows.append({"store": bucket["store"], "region": bucket["region"], "net_sales": round(bucket["promo_sales"], 2)})
            elif bucket["baseline_sales"] <= 0:
                rows.append({"store": bucket["store"], "region": bucket["region"], "sales_lift": None})
            else:
                rows.append(
                    {
                        "store": bucket["store"],
                        "region": bucket["region"],
                        "sales_lift": bucket["promo_sales"] / bucket["baseline_sales"] - 1,
                    }
                )
        return rows[:limit]
    rows = [{"sku": figures.get("sku_name") or "promo sku", "net_sales": round(figures["promo_sales"], 2)}]
    return rows[:limit]


def _render(rows: list[dict], kind: str) -> str:
    parts = []
    for row in rows:
        if "store" in row:
            name = row["store"]
        elif "region" in row:
            name = row["region"]
        else:
            name = row.get("scope") or "total"
        if kind.startswith("sales_lift"):
            if row.get("sales_lift") is None:
                parts.append(f"{name} lift is undefined because the baseline is not positive")
            else:
                parts.append(f"{name} {row['sales_lift'] * 100:.1f} percent")
        elif "gross_margin" in row:
            parts.append(f"{name} ${row['gross_margin']:,.2f}")
        else:
            parts.append(f"{name} ${row['net_sales']:,.2f}")
    return "; ".join(parts)


def _sql(promo, store_ids: set[str], kind: str, limit: int) -> str:
    safe_ids = [store_id for store_id in sorted(store_ids) if re.fullmatch(r"W-\d+", store_id)]
    id_list = ", ".join(f"'{store_id}'" for store_id in safe_ids)
    if kind == "net_sales_by_sku":
        group = "sku_id"
    elif kind.endswith("_by_store"):
        group = "store_id"
    else:
        group = "region"
    if kind.startswith("sales_lift"):
        measure = (
            f"SUM(CASE WHEN sale_date BETWEEN DATE '{promo.start.isoformat()}' "
            f"AND DATE '{promo.end.isoformat()}' THEN net_sales END) AS promo_sales"
        )
    else:
        measure = "SUM(net_sales) AS net_sales"
    return (
        f"SELECT {group}, {measure} FROM {glue_table('daily_sales')} "
        f"WHERE sku_id = '{promo.sku_id}' AND store_id IN ({id_list}) "
        f"GROUP BY {group} ORDER BY {group} LIMIT {int(limit)}"
    )


def _breakout_stop(label: str, kind: str) -> dict:
    return _bare(
        "STOP",
        "unsupported_breakout",
        label,
        f"{label} is not answered. Store is not an official breakout, and this query has no store level rows to show. No network total was substituted.",
        kind,
    )


def _denied(label: str, message: str, kind: str) -> dict:
    return _bare("DENIED", "denied", label, message, kind)


def _stop_missing(label: str, kind: str) -> dict:
    return _bare(
        "STOP",
        "missing_data",
        label,
        f"{label} is not answered. The sales source is missing coverage for that query. No estimate is used.",
        kind,
    )


def _stop_zero(label: str, kind: str) -> dict:
    return _bare(
        "STOP",
        "zero_baseline",
        label,
        f"{label} is not answered. Baseline sales are 0. That is not the same as missing, and sales lift is undefined.",
        kind,
    )


def _bare(decision: str, reason: str, label: str, message: str, kind: str) -> dict:
    return {
        "decision": decision,
        "reason": reason,
        "metric": kind,
        "metric_label": label,
        "message": message,
        "evidence": [],
        "preview": None,
        "apply_enabled": False,
        "writes": [],
        "charts": [],
        "highlights": [],
        "loop": {"lookups": 0, "cap": 4, "tools": [], "refused": []},
        "proposal": None,
        "model_explanation": None,
    }
