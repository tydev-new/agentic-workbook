"""Workbook writes: live formulas, formula bar provenance, and append only lineage.

Every raw number is ``=<value>+N("...")``. Derived cells are spreadsheet
formulas (``=B2/C2-1``, ``=I2/G2``, ``=E2-I2*K2``, ``=SUM(...)``). The hidden
``_lineage`` tab is append only and is stamped by the Sheets or Excel client.
"""

from __future__ import annotations

import math
import os
from datetime import date
from typing import Iterable

from agent.catalog import (
    AS_OF_UTC,
    LINEAGE_COLUMNS,
    PROMOS,
    SKUS_BY_ID,
    W128_ID,
    STORES_BY_ID,
)
from agent.metrics import (
    baseline_dates,
    exception_rows,
    exclusion_cutoff,
    h1_shrink,
    promo_network_row,
    promo_store_rows,
    top_sku_rows,
    trend_rows,
)
from agent.routing import select_promo, trend_metric

EXCEL_FORMULA_MAX = 255
NOTE_CAP = 250
CHART_WIDTH = 760
CHART_HEIGHT = 380

PROMO_RULES = ("HB-2.1", "HB-2.2", "HB-3.1", "HB-3.4", "HB-3.7", "HB-3.8", "HB-4.1", "HB-4.2")
MARGIN_RULES = ("HB-2.1", "HB-2.3", "HB-3.1", "HB-3.3", "HB-3.4", "HB-3.5", "HB-4.1", "HB-4.2")
TREND_RULES = ("HB-1.3", "HB-2.1", "HB-2.3", "HB-3.1", "HB-4.1", "HB-4.2")
SHRINK_RULES = ("HB-2.1", "HB-2.4", "HB-3.6", "HB-4.1", "HB-4.2", "HB-4.3")


def _format_number(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("sourced values must be numbers")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("sourced values must be finite")
    nearest = round(number)
    if abs(number - nearest) < 1e-9 and abs(nearest) < 10**15:
        return str(int(nearest))
    rendered = f"{number:.6f}".rstrip("0").rstrip(".")
    if rendered in {"-0", ""}:
        return "0"
    return rendered


def _even_trailing_quotes(text: str) -> str:
    """Drop a cut that landed in the middle of a doubled quote."""
    count = 0
    index = len(text) - 1
    while index >= 0 and text[index] == '"':
        count += 1
        index -= 1
    if count % 2:
        return text[:-1]
    return text


def _sourced(val, note) -> str:
    """Wrap a raw number so the formula bar shows its provenance note.

    Internal quotes are doubled. The note is capped at 250 characters, then
    shortened again until the whole formula is within Excel's 255 character limit.
    """
    rendered = _format_number(val)
    text = "" if note is None else str(note)
    text = text.replace('"', '""')
    if len(text) > NOTE_CAP:
        text = _even_trailing_quotes(text[:NOTE_CAP])
    prefix = f'={rendered}+N("'
    suffix = '")'
    while text and len(prefix) + len(text) + len(suffix) > EXCEL_FORMULA_MAX:
        text = _even_trailing_quotes(text[:-1])
    formula = prefix + text + suffix
    if len(formula) > EXCEL_FORMULA_MAX:
        raise ValueError("sourced formula exceeds the Excel 255 character limit")
    return formula


def provenance(table: str, metric: str, scope: str, rules: Iterable[str], as_of: str = AS_OF_UTC) -> str:
    return f"AWS Context: {table} | {metric} | {scope} | {','.join(rules)} | {as_of} | _lineage"


def glue_table(table: str) -> str:
    """ExecuteSql table reference. Account and region stay placeholders until a live call."""
    return f'"arn:aws:glue:<REGION>:<ACCOUNT_ID>:table/merchandising/{table}"'


def initial_state(payload: dict | None = None) -> dict:
    payload = payload or {}
    return {
        "user_email": str(payload.get("user_email") or ""),
        "applied_at_utc": str(payload.get("applied_at_utc") or ""),
        "as_of_utc": str(payload.get("as_of_utc") or AS_OF_UTC),
        "steps": [],
    }


def _remember(state: dict, **step) -> None:
    state.setdefault("steps", []).append(step)


def build_lineage(state: dict, target_tab: str, prompt: str) -> dict:
    """Append only ``_lineage`` write. The client stamps time and email on apply."""
    steps = list(state.get("steps") or [])
    if not steps:
        steps = [
            {
                "step": state.get("step", "governed_query"),
                "target_tab": target_tab,
                "as_of_utc": state.get("as_of_utc", AS_OF_UTC),
                "row_count": state.get("row_count", 0),
                "handbook_rules": state.get("handbook_rules", ""),
                "source": state.get("source", "daily_sales"),
                "sql": state.get("sql", ""),
            }
        ]
    values = [list(LINEAGE_COLUMNS)]
    for step in steps:
        values.append(
            [
                state.get("applied_at_utc", ""),
                state.get("user_email", ""),
                step.get("target_tab", target_tab),
                prompt,
                step.get("step", ""),
                step.get("as_of_utc", state.get("as_of_utc", AS_OF_UTC)),
                step.get("row_count", 0),
                step.get("handbook_rules", ""),
                step.get("source", "daily_sales"),
                step.get("sql", ""),
            ]
        )
    return {
        "sheet": "_lineage",
        "hidden": True,
        "mode": "append",
        "range": "A1",
        "values": values,
    }


def _pad(row: list, width: int) -> list:
    if len(row) >= width:
        return list(row)
    return list(row) + [""] * (width - len(row))


def _chart(sheet: str, chart_type: str, title: str, range_a1: str, anchor: str, reverse: bool = False) -> dict:
    return {
        "sheet": sheet,
        "type": chart_type,
        "title": title,
        "range": range_a1,
        "anchor": anchor,
        "width": CHART_WIDTH,
        "height": CHART_HEIGHT,
        "reverseCategories": reverse or chart_type == "BAR",
    }


def _write(sheet: str, values: list, formats: dict | None = None, mode: str = "replace") -> dict:
    return {
        "sheet": sheet,
        "mode": mode,
        "hidden": False,
        "range": "A1",
        "values": values,
        "formats": formats or {},
    }


def _rules(rules: Iterable[str]) -> str:
    return ",".join(rules)


def _money(value: float) -> str:
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.0f}"


def _percent(value: float) -> str:
    return f"{value * 100:.1f} percent"


def _lift(current: float, baseline: float) -> float:
    if baseline == 0:
        return 0.0
    return current / baseline - 1


def promo_sql(promo) -> str:
    cutoff = exclusion_cutoff(promo.end).isoformat()
    base = baseline_dates(promo)
    sales = glue_table("daily_sales")
    stores = glue_table("stores")
    return (
        'SELECT "s"."store_id" AS "store_id", "s"."store_name" AS "store_name", '
        f"SUM(CASE WHEN \"d\".\"sale_date\" BETWEEN DATE '{promo.start.isoformat()}' "
        f"AND DATE '{promo.end.isoformat()}' THEN \"d\".\"net_sales\" ELSE 0 END) AS \"promo_sales\", "
        f"SUM(CASE WHEN \"d\".\"sale_date\" BETWEEN DATE '{base[0].isoformat()}' "
        f"AND DATE '{base[-1].isoformat()}' THEN \"d\".\"net_sales\" ELSE 0 END) AS \"baseline_sales\", "
        f"SUM(CASE WHEN \"d\".\"sale_date\" BETWEEN DATE '{promo.start.isoformat()}' "
        f"AND DATE '{promo.end.isoformat()}' THEN \"d\".\"units\" ELSE 0 END) AS \"promo_units\" "
        f"FROM {sales} AS \"d\" "
        f"JOIN {stores} AS \"s\" ON \"d\".\"store_id\" = \"s\".\"store_id\" "
        f"WHERE \"d\".\"sku_id\" = '{promo.sku_id}' "
        f"AND \"s\".\"opened_on\" <= DATE '{cutoff}' "
        f"AND (\"d\".\"sale_date\" BETWEEN DATE '{base[0].isoformat()}' AND DATE '{promo.end.isoformat()}') "
        'GROUP BY "s"."store_id", "s"."store_name" '
        'ORDER BY "s"."store_id"'
    )


def _use_context_rows(statement: str, tables: list[str]) -> list[dict] | None:
    mode = os.environ.get("EXECUTION_MODE", "local").strip().lower() or "local"
    if mode != "context":
        return None
    from agent.context_exec import execute_sql

    return execute_sql(statement, tables)


def _promo_rows(promo):
    remote = _use_context_rows(promo_sql(promo), ["daily_sales", "stores"])
    if remote is None:
        return promo_store_rows(promo)
    sku = SKUS_BY_ID[promo.sku_id]
    rows = []
    for item in remote:
        rows.append(
            {
                "store_id": item["store_id"],
                "store_name": item.get("store_name") or STORES_BY_ID[item["store_id"]].name,
                "promo_sales": round(float(item["promo_sales"]), 2),
                "baseline_sales": round(float(item["baseline_sales"]), 2),
                "promo_units": round(float(item["promo_units"]), 2),
                "baseline_units": round(float(item.get("baseline_units") or 0), 2),
                "promo_days": promo.length_days,
                "unit_cost": sku.unit_cost,
                "sku_id": sku.sku_id,
                "sku_name": sku.name,
            }
        )
    return rows


def _store_promo_grid(promo, rows: list[dict]) -> tuple[list, str]:
    """Store grain promo sheet. Data starts on row 2 so the sample formulas are literal."""
    width = 14
    header = _pad(
        [
            "Store",
            "Promo Net Sales",
            "Baseline Net Sales",
            "Sales Lift",
            "Promo Net Sales",
            "Gross Margin",
            "Promo Days",
            "Units per Day",
            "Promo Units",
            "Baseline Units",
            "Unit Cost",
        ],
        12,
    ) + ["Store", "Sales Lift"]
    values = [header]
    for offset, row in enumerate(rows):
        line = offset + 2
        scope = f"{promo.name} | {row['store_id']} {row['store_name']}"
        values.append(
            _pad(
                [
                    f"{row['store_id']} {row['store_name']}",
                    _sourced(row["promo_sales"], provenance("daily_sales", "net_sales", scope, PROMO_RULES)),
                    _sourced(
                        row["baseline_sales"],
                        provenance("daily_sales", "baseline_net_sales", scope, PROMO_RULES),
                    ),
                    f"=B{line}/C{line}-1",
                    f"=B{line}",
                    f"=E{line}-I{line}*K{line}",
                    _sourced(row["promo_days"], provenance("promo_calendar", "promo_days", scope, PROMO_RULES)),
                    f"=I{line}/G{line}",
                    _sourced(row["promo_units"], provenance("daily_sales", "units", scope, PROMO_RULES)),
                    _sourced(
                        row["baseline_units"],
                        provenance("daily_sales", "baseline_units", scope, PROMO_RULES),
                    ),
                    _sourced(row["unit_cost"], provenance("products", "unit_cost", row["sku_name"], ("HB-3.3", "HB-3.8"))),
                ],
                12,
            )
            + [f"=A{line}", f"=D{line}"]
        )
    last = 1 + len(rows)
    total = last + 1
    values.append(
        _pad(
            [
                "All eligible stores",
                f"=SUM(B2:B{last})",
                f"=SUM(C2:C{last})",
                f"=B{total}/C{total}-1",
                f"=B{total}",
                f"=SUM(F2:F{last})",
                "=G2",
                f"=I{total}/G{total}",
                f"=SUM(I2:I{last})",
                f"=SUM(J2:J{last})",
                "",
            ],
            width,
        )
    )
    values.append([""] * width)
    values.append(
        _pad(
            [
                "HB-2.1",
                (
                    f"{W128_ID} Cedar Opening opened 2026-05-11 and is excluded when its age at "
                    "period end is under 60 days. HB-2.2 compares observed promo sales with the "
                    "prior window of the same length. No ad hoc adjustment is applied."
                ),
            ],
            width,
        )
    )
    return values, f"M1:N{last}"


def build_promo_performance(prompt: str, state: dict | None = None) -> dict:
    state = state or initial_state()
    promo = select_promo(prompt)
    if promo is None:
        return _build_promo_calendar(prompt, state)
    rows = _promo_rows(promo)
    values, chart_range = _store_promo_grid(promo, rows)
    sales = sum(row["promo_sales"] for row in rows)
    baseline = sum(row["baseline_sales"] for row in rows)
    margin = sum(row["promo_sales"] - row["promo_units"] * row["unit_cost"] for row in rows)
    lift = _lift(sales, baseline)
    sql = promo_sql(promo)
    _remember(
        state,
        step="promo_performance",
        target_tab=promo.name,
        as_of_utc=state["as_of_utc"],
        row_count=len(rows),
        handbook_rules=_rules(PROMO_RULES),
        source="daily_sales",
        sql=sql,
    )
    excluded = f"{W128_ID} Cedar Opening is excluded under HB-2.1."
    highlights = [
        f"{promo.name} sales lift is {_percent(lift)} versus the prior {promo.length_days} days.",
        f"{len(rows)} eligible stores are in the window. {excluded}",
        f"Promo window gross margin is {_money(margin)}. HB-2.2 leaves the comparison unadjusted.",
    ]
    return _package(
        intent="promo_performance",
        title=f"{promo.name} promo lift",
        highlights=highlights,
        state=state,
        prompt=prompt,
        target_tab=promo.name,
        writes=[
            _write(
                promo.name,
                values,
                {
                    "currency": ["B", "C", "E", "F"],
                    "percent": ["D"],
                    "number": ["G", "H", "I", "J", "K"],
                },
            )
        ],
        charts=[
            _chart(
                promo.name,
                "COLUMN",
                f"{promo.name} sales lift by store",
                chart_range,
                f"A{len(rows) + 7}",
            )
        ],
        handbook_rules=list(PROMO_RULES),
    )


def _build_promo_calendar(prompt: str, state: dict) -> dict:
    sheet = "Promo Calendar"
    width = 14
    header = _pad(
        [
            "Promotion",
            "Promo Net Sales",
            "Baseline Net Sales",
            "Sales Lift",
            "Promo Net Sales",
            "Gross Margin",
            "Promo Days",
            "Units per Day",
            "Promo Units",
            "SKU",
            "Unit Cost",
        ],
        12,
    ) + ["Promotion", "Sales Lift"]
    values = [header]
    sql_parts = []
    for offset, promo in enumerate(PROMOS):
        line = offset + 2
        summary = promo_network_row(promo)
        scope = promo.name
        sql_parts.append(promo_sql(promo))
        values.append(
            _pad(
                [
                    promo.name,
                    _sourced(summary["promo_sales"], provenance("daily_sales", "net_sales", scope, PROMO_RULES)),
                    _sourced(
                        summary["baseline_sales"],
                        provenance("daily_sales", "baseline_net_sales", scope, PROMO_RULES),
                    ),
                    f"=B{line}/C{line}-1",
                    f"=B{line}",
                    f"=E{line}-I{line}*K{line}",
                    _sourced(summary["promo_days"], provenance("promo_calendar", "promo_days", scope, PROMO_RULES)),
                    f"=I{line}/G{line}",
                    _sourced(summary["promo_units"], provenance("daily_sales", "units", scope, PROMO_RULES)),
                    summary["sku_name"],
                    _sourced(summary["unit_cost"], provenance("products", "unit_cost", summary["sku_name"], ("HB-3.3", "HB-3.8"))),
                ],
                12,
            )
            + [f"=A{line}", f"=D{line}"]
        )
    last = 1 + len(PROMOS)
    sql = "\n".join(sql_parts)
    _remember(
        state,
        step="promo_performance",
        target_tab=sheet,
        as_of_utc=state["as_of_utc"],
        row_count=len(PROMOS),
        handbook_rules=_rules(PROMO_RULES),
        source="daily_sales",
        sql=sql,
    )
    return _package(
        intent="promo_performance",
        title="Promotion calendar",
        highlights=[
            "Eight governed promotions, each compared with the prior window of the same length.",
            "HB-2.2 keeps every comparison on observed sales. No ad hoc adjustment is applied.",
            f"{W128_ID} Cedar Opening stays out of any period it has not aged into.",
        ],
        state=state,
        prompt=prompt,
        target_tab=sheet,
        writes=[
            _write(
                sheet,
                values,
                {"currency": ["B", "C", "E", "F"], "percent": ["D"], "number": ["G", "H", "I", "K"]},
            )
        ],
        charts=[_chart(sheet, "COLUMN", "Sales lift by promotion", f"M1:N{last}", "A16")],
        handbook_rules=list(PROMO_RULES),
    )


def build_top_skus(prompt: str, state: dict | None = None) -> dict:
    state = state or initial_state()
    sheet = "SKU Margin"
    month = "2026-06"
    rows = top_sku_rows(month)
    header = _pad(
        ["Rank", "SKU", "Net Sales", "Units", "Unit Cost", "COGS", "Gross Margin", "Margin Rate"],
        9,
    ) + ["SKU", "Gross Margin"]
    values = [header]
    for offset, row in enumerate(rows):
        line = offset + 2
        scope = f"{month} | {row['sku_name']} | eligible stores"
        values.append(
            _pad(
                [
                    f"=ROW()-1",
                    row["sku_name"],
                    _sourced(row["net_sales"], provenance("daily_sales", "net_sales", scope, MARGIN_RULES)),
                    _sourced(row["units"], provenance("daily_sales", "units", scope, MARGIN_RULES)),
                    _sourced(row["unit_cost"], provenance("products", "unit_cost", row["sku_name"], ("HB-3.3",))),
                    f"=D{line}*E{line}",
                    f"=C{line}-F{line}",
                    f"=G{line}/C{line}",
                ],
                9,
            )
            + [f"=B{line}", f"=G{line}"]
        )
    last = 1 + len(rows)
    total = last + 1
    values.append(
        _pad(
            [
                "",
                "All 12 SKUs",
                f"=SUM(C2:C{last})",
                f"=SUM(D2:D{last})",
                "",
                f"=SUM(F2:F{last})",
                f"=SUM(G2:G{last})",
                f"=G{total}/C{total}",
            ],
            11,
        )
    )
    top = rows[0]
    top_margin = top["net_sales"] - top["units"] * top["unit_cost"]
    sql = (
        f"SELECT \"p\".\"sku_name\", SUM(\"d\".\"net_sales\") AS \"net_sales\", SUM(\"d\".\"units\") AS \"units\" "
        f"FROM {glue_table('daily_sales')} AS \"d\" "
        f"JOIN {glue_table('products')} AS \"p\" ON \"d\".\"sku_id\" = \"p\".\"sku_id\" "
        f"JOIN {glue_table('stores')} AS \"s\" ON \"d\".\"store_id\" = \"s\".\"store_id\" "
        f"WHERE \"d\".\"sale_date\" BETWEEN DATE '2026-06-01' AND DATE '2026-06-30' "
        f"AND \"s\".\"opened_on\" <= DATE '{exclusion_cutoff(date(2026, 6, 30)).isoformat()}' "
        'GROUP BY "p"."sku_name" ORDER BY "net_sales" DESC'
    )
    _remember(
        state,
        step="top_skus_performance",
        target_tab=sheet,
        as_of_utc=state["as_of_utc"],
        row_count=len(rows),
        handbook_rules=_rules(MARGIN_RULES),
        source="daily_sales",
        sql=sql,
    )
    return _package(
        intent="top_skus_performance",
        title="Top 12 produce SKUs by gross margin",
        highlights=[
            f"June 2026 gross margin leader is {top['sku_name']} at {_money(top_margin)}.",
            "All 12 produce SKUs are ranked. Margin dollars use live formulas on sourced sales, units, and unit cost.",
            f"{W128_ID} Cedar Opening is outside the June 2026 window under HB-2.1.",
        ],
        state=state,
        prompt=prompt,
        target_tab=sheet,
        writes=[
            _write(
                sheet,
                values,
                {"currency": ["C", "F", "G"], "percent": ["H"], "number": ["D", "E"]},
            )
        ],
        charts=[
            _chart(
                sheet,
                "BAR",
                "June 2026 gross margin by SKU",
                f"J1:K{last}",
                "A18",
                reverse=True,
            )
        ],
        handbook_rules=list(MARGIN_RULES),
    )


def build_monthly_trend(prompt: str, state: dict | None = None) -> dict:
    state = state or initial_state()
    metric = trend_metric(prompt)
    sheet = "Shrink Trend" if metric == "shrink" else "Revenue Trend"
    label = "Shrink" if metric == "shrink" else "Net Sales"
    source_metric = "shrink" if metric == "shrink" else "net_sales"
    rules = tuple(dict.fromkeys(TREND_RULES + (("HB-3.6",) if metric == "shrink" else ())))
    rows = trend_rows(source_metric)
    header = ["Month", label, "Change vs prior month"]
    values = [header]
    for offset, row in enumerate(rows):
        line = offset + 2
        change = "" if offset == 0 else f'=IF(B{line - 1}=0,"",B{line}/B{line - 1}-1)'
        values.append(
            [
                row["month"],
                _sourced(
                    row["value"],
                    provenance("daily_sales", source_metric, f"{row['month']} | eligible stores", rules),
                ),
                change,
            ]
        )
    last = 1 + len(rows)
    total = last + 1
    values.append(["Total", f"=SUM(B2:B{last})", ""])
    sql = (
        'SELECT "month", SUM("measure") AS "measure" FROM ('
        f'SELECT to_char(date_trunc(\'month\', "d"."sale_date"), \'YYYY-MM\') AS "month", '
        f'SUM("d"."{source_metric}") AS "measure" '
        f"FROM {glue_table('daily_sales')} AS \"d\" "
        f"JOIN {glue_table('stores')} AS \"s\" ON \"d\".\"store_id\" = \"s\".\"store_id\" "
        "WHERE \"d\".\"sale_date\" BETWEEN DATE '2025-01-01' AND DATE '2026-06-30' "
        "AND \"s\".\"opened_on\" <= (date_trunc('month', \"d\".\"sale_date\") + INTERVAL '1 month' "
        "- INTERVAL '1 day' - INTERVAL '60 day') "
        'GROUP BY 1) AS "governed" GROUP BY "month" ORDER BY "month"'
    )
    _remember(
        state,
        step="monthly_trend",
        target_tab=sheet,
        as_of_utc=state["as_of_utc"],
        row_count=len(rows),
        handbook_rules=_rules(rules),
        source="daily_sales",
        sql=sql,
    )
    pretty = "shrink" if metric == "shrink" else "revenue"
    return _package(
        intent="monthly_trend",
        title=f"18 month produce {pretty} trend",
        highlights=[
            f"Eighteen governed months, 2025-01 through 2026-06, for produce {pretty}.",
            "Each month keeps only stores that were open at least 60 days before month end.",
            f"The total cell is a live =SUM(B2:B{last}) formula.",
        ],
        state=state,
        prompt=prompt,
        target_tab=sheet,
        writes=[
            _write(
                sheet,
                values,
                {"currency": ["B"] if metric != "shrink" else [], "number": ["B"] if metric == "shrink" else [], "percent": ["C"]},
            )
        ],
        charts=[_chart(sheet, "LINE", f"Produce {pretty}, 2025-01 to 2026-06", f"A1:B{last}", f"A{total + 2}")],
        handbook_rules=list(rules),
    )


def build_shrink_yoy(prompt: str, state: dict | None = None) -> dict:
    state = state or initial_state()
    regions_2025, stores_2025 = h1_shrink(2025)
    regions_2026, stores_2026 = h1_shrink(2026)
    region_sheet = "Shrink YoY"
    region_header = ["Region", "Shrink H1 2025", "Shrink H1 2026", "YoY", "Change"]
    region_values = [region_header]
    for offset, region in enumerate(("Atlantic", "Central", "Mountain", "Pacific")):
        line = offset + 2
        scope = f"{region} | H1"
        region_values.append(
            [
                region,
                _sourced(regions_2025[region], provenance("daily_sales", "shrink", f"{scope} 2025", SHRINK_RULES)),
                _sourced(regions_2026[region], provenance("daily_sales", "shrink", f"{scope} 2026", SHRINK_RULES)),
                f"=C{line}/B{line}-1",
                f"=C{line}-B{line}",
            ]
        )
    region_values.append(["All regions", "=SUM(B2:B5)", "=SUM(C2:C5)", "=C6/B6-1", "=C6-B6"])

    driver_sheet = "Store Drivers"
    drivers = []
    for store_id, prior in stores_2025.items():
        current = stores_2026.get(store_id, 0.0)
        if prior == 0 and current == 0:
            continue
        store = STORES_BY_ID[store_id]
        drivers.append((current - prior, store, prior, current))
    drivers.sort(key=lambda item: (-item[0], item[1].store_id))
    driver_values = [["Store", "Region", "Shrink H1 2025", "Shrink H1 2026", "YoY Dollars", "YoY"]]
    for offset, (_delta, store, prior, current) in enumerate(drivers):
        line = offset + 2
        scope = f"{store.store_id} {store.name}"
        driver_values.append(
            [
                f"{store.store_id} {store.name}",
                store.region,
                _sourced(prior, provenance("daily_sales", "shrink", f"{scope} | H1 2025", SHRINK_RULES)),
                _sourced(current, provenance("daily_sales", "shrink", f"{scope} | H1 2026", SHRINK_RULES)),
                f"=D{line}-C{line}",
                f'=IF(C{line}=0,"",D{line}/C{line}-1)',
            ]
        )

    exception_sheet = "Exceptions"
    exceptions = exception_rows()
    exception_values = [[
        "Rule",
        "Store",
        "Store Name",
        "Opened",
        "Period",
        "Period End",
        "Age Days",
        "Action",
        "Detail",
    ]]
    for item in exceptions:
        scope = f"{item['store_id']} | {item['period']}"
        exception_values.append(
            [
                item["rule"],
                item["store_id"],
                item["store_name"],
                item["opened"],
                item["period"],
                item["period_end"],
                _sourced(
                    item["age_days"],
                    provenance("stores", "store_age_days", scope, ("HB-2.1", "HB-4.3")),
                ),
                item["action"],
                "Opened fewer than 60 days before period end, so the period is excluded.",
            ]
        )

    sql = (
        'SELECT "s"."region", SUM("d"."shrink") AS "shrink" '
        f"FROM {glue_table('daily_sales')} AS \"d\" "
        f"JOIN {glue_table('stores')} AS \"s\" ON \"d\".\"store_id\" = \"s\".\"store_id\" "
        "WHERE \"d\".\"sale_date\" BETWEEN DATE '2026-01-01' AND DATE '2026-06-30' "
        "AND \"s\".\"opened_on\" <= (date_trunc('month', \"d\".\"sale_date\") + INTERVAL '1 month' "
        "- INTERVAL '1 day' - INTERVAL '60 day') "
        'GROUP BY "s"."region" ORDER BY "s"."region"'
    )
    _remember(
        state,
        step="shrink_yoy",
        target_tab=region_sheet,
        as_of_utc=state["as_of_utc"],
        row_count=4,
        handbook_rules=_rules(SHRINK_RULES),
        source="daily_sales",
        sql=sql,
    )
    _remember(
        state,
        step="shrink_drivers",
        target_tab=driver_sheet,
        as_of_utc=state["as_of_utc"],
        row_count=len(drivers),
        handbook_rules=_rules(SHRINK_RULES),
        source="daily_sales",
        sql=sql,
    )
    _remember(
        state,
        step="exceptions",
        target_tab=exception_sheet,
        as_of_utc=state["as_of_utc"],
        row_count=len(exceptions),
        handbook_rules="HB-2.1,HB-4.3",
        source="stores",
        sql="SELECT \"store_id\", \"opened_on\" FROM " + glue_table("stores") + " WHERE \"opened_on\" > DATE '2026-01-01'",
    )
    leader = drivers[0][1] if drivers else None
    leader_text = (
        f"Largest H1 shrink dollar increase is {leader.store_id} {leader.name}."
        if leader
        else "No store level shrink movement."
    )
    return _package(
        intent="shrink_yoy",
        title="Year over year shrink",
        highlights=[
            "H1 2026 shrink is compared with H1 2025 for eligible stores only.",
            leader_text,
            f"{W128_ID} Cedar Opening is listed on Exceptions and is not a governed driver.",
        ],
        state=state,
        prompt=prompt,
        target_tab=region_sheet,
        writes=[
            _write(region_sheet, region_values, {"currency": ["B", "C", "E"], "percent": ["D"]}),
            _write(driver_sheet, driver_values, {"currency": ["C", "D", "E"], "percent": ["F"]}),
            _write(exception_sheet, exception_values, {"number": ["G"]}),
        ],
        charts=[
            _chart(region_sheet, "COLUMN", "H1 shrink by region", "A1:C5", "A10"),
        ],
        handbook_rules=list(SHRINK_RULES),
    )


def _package(intent, title, highlights, state, prompt, target_tab, writes, charts, handbook_rules) -> dict:
    lineage = build_lineage(state, target_tab, prompt)
    return {
        "intent": intent,
        "title": title,
        "highlights": highlights,
        "as_of_utc": state.get("as_of_utc", AS_OF_UTC),
        "handbook_rules": handbook_rules,
        "writes": list(writes) + [lineage],
        "charts": charts,
    }


def run_governed(prompt: str, payload: dict | None = None) -> dict:
    """Deterministic shell. Numbers come from handbook math, never from the model."""
    from agent.routing import route_intent

    state = initial_state(payload)
    intent = route_intent(prompt)
    if intent == "top_skus_performance":
        result = build_top_skus(prompt, state)
    elif intent == "monthly_trend":
        result = build_monthly_trend(prompt, state)
    elif intent == "shrink_yoy":
        result = build_shrink_yoy(prompt, state)
    else:
        result = build_promo_performance(prompt, state)
    result["observability"] = {
        "sink": "cloudwatch-genai",
        "intent": result["intent"],
        "rules": result["handbook_rules"],
    }
    _emit_trace(result["intent"], prompt, result["handbook_rules"])
    return result


def _emit_trace(intent: str, prompt: str, rules: list[str]) -> None:
    """Attach GenAI span attributes when an OpenTelemetry SDK is already configured."""
    try:
        from opentelemetry import trace
    except Exception:
        return
    tracer = trace.get_tracer("agenticworkbook")
    with tracer.start_as_current_span("governed_intent") as span:
        span.set_attribute("gen_ai.system", "aws.bedrock")
        span.set_attribute("gen_ai.operation.name", "workbook")
        span.set_attribute("agenticworkbook.intent", intent)
        span.set_attribute("agenticworkbook.rules", ",".join(rules))
        span.set_attribute("agenticworkbook.prompt_chars", len(prompt or ""))
