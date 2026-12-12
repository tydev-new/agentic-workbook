"""Governed shell tests. No AWS calls, no model calls, no secrets."""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from pathlib import Path

from agent.catalog import (
    DATASET_END,
    DATASET_START,
    LINEAGE_COLUMNS,
    MIN_STORE_AGE_DAYS,
    PROMOS,
    SKUS,
    STORES,
    W128_ID,
    W128_OPENED,
)
from agent.main import (
    _sourced,
    build_lineage,
    route_intent,
    run_governed,
    store_age_days,
    store_is_eligible,
)
from agent.metrics import (
    baseline_dates,
    baseline_is_contiguous,
    month_totals,
    raw_month_metric,
    raw_promo_net_sales,
)
from agent.routing import select_promo

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_SKUS = {
    "Bananas",
    "Strawberries 1lb",
    "Blueberries 1pt",
    "Hass Avocados",
    "Honeycrisp Apples",
    "Roma Tomatoes",
    "Baby Spinach 5oz",
    "Seedless Grapes",
    "Navel Oranges",
    "Organic Carrots 2lb",
    "Raspberries 6oz",
    "Red Bell Peppers",
}


def _formulas(values):
    found = []
    for row in values:
        for cell in row:
            if isinstance(cell, str) and cell.startswith("="):
                found.append(cell)
    return found


def _sheet(result, name):
    for write in result["writes"]:
        if write["sheet"] == name:
            return write
    raise AssertionError(name)


def _sourced_value(cell):
    assert isinstance(cell, str) and cell.startswith("=") and '+N("' in cell
    assert len(cell) <= 255
    return float(cell.split("+N(", 1)[0][1:])


def test_sourced_escapes_quotes_and_stays_within_excel_limit():
    assert _sourced(3, 'say "hi"') == '=3+N("say ""hi""")'
    short = _sourced(12.5, "AWS Context: daily_sales | net_sales | demo | HB-2.1 | 2026-06-30T23:59:59Z | _lineage")
    assert short.startswith('=12.5+N("')
    assert short.endswith('")')
    assert len(short) <= 255

    huge = '"quoted" ' + ("x" * 500)
    formula = _sourced(1, huge)
    assert len(formula) <= 255
    inner = formula[formula.index('+N("') + 4 : formula.rfind('")')]
    assert len(inner) <= 250
    assert '""' in formula

    capped = _sourced(42, "n" * 500)
    assert len(capped) <= 255
    assert capped.startswith('=42+N("')


def test_store_catalog_and_hb21_window():
    assert len(STORES) == 25
    assert len(SKUS) == 12
    assert {sku.name for sku in SKUS} == REQUIRED_SKUS
    cedar = next(store for store in STORES if store.store_id == W128_ID)
    assert cedar.name == "Cedar Opening"
    assert cedar.opened == W128_OPENED == date(2026, 5, 11)
    june_end = date(2026, 6, 30)
    assert store_age_days(W128_OPENED, june_end) == 50
    assert store_is_eligible(W128_OPENED, june_end) is False
    assert store_is_eligible(june_end - timedelta(days=MIN_STORE_AGE_DAYS), june_end) is True
    assert store_is_eligible(june_end - timedelta(days=MIN_STORE_AGE_DAYS - 1), june_end) is False
    assert len(PROMOS) == 8
    bash = next(promo for promo in PROMOS if promo.promo_id == "PR-2602")
    assert bash.name == "Blueberry Bash"
    assert bash.start == date(2026, 6, 10) and bash.end == date(2026, 6, 23)


def test_every_promo_baseline_is_inside_the_dataset():
    for promo in PROMOS:
        days = baseline_dates(promo)
        assert len(days) == promo.length_days
        assert baseline_is_contiguous(days)
        assert DATASET_START <= days[0] <= days[-1] < promo.start
        assert promo.end <= DATASET_END


def test_intent_routing():
    assert route_intent("Blueberry Bash promo lift for June 2026 with a column chart") == "promo_performance"
    assert route_intent("Summer Banana Days promo lift with a column chart") == "promo_performance"
    assert route_intent("Top 12 produce SKUs by gross margin dollars with a bar chart") == "top_skus_performance"
    assert route_intent("18 month produce revenue trend from 2025-01 through 2026-06") == "monthly_trend"
    assert route_intent("monthly shrink trend") == "monthly_trend"
    assert route_intent("year over year shrink by region") == "shrink_yoy"
    assert route_intent("") == "promo_performance"
    assert select_promo("Summer Banana Days promo lift").promo_id == "PR-2503"
    assert select_promo("all 8 promotions") is None


def test_blueberry_bash_sheet_formulas_chart_and_lineage():
    prompt = "Blueberry Bash promo lift for June 2026 with a column chart"
    result = run_governed(prompt)
    assert result["intent"] == "promo_performance"
    write = _sheet(result, "Blueberry Bash")
    assert write["mode"] == "replace"
    values = write["values"]
    assert values[1][3] == "=B2/C2-1"
    assert values[1][5] == "=E2-I2*K2"
    assert values[1][7] == "=I2/G2"
    formulas = _formulas(values)
    assert any(item.startswith("=SUM(") for item in formulas)
    assert not any("adjusted" in str(cell).lower() for row in values for cell in row)
    stores = [row[0] for row in values[1:] if isinstance(row[0], str) and row[0].startswith("W-")]
    assert len(stores) == 24
    assert all(not store.startswith(W128_ID) for store in stores)
    assert _sourced_value(values[1][1]) > 0
    assert _sourced_value(values[1][2]) > 0
    for row in values:
        for cell in row:
            if isinstance(cell, str) and "+N(" in cell:
                assert len(cell) <= 255
                assert cell.startswith("=") and cell.endswith('")')
    chart = result["charts"][0]
    assert chart["type"] == "COLUMN"
    assert chart["width"] == 760 and chart["height"] == 380
    assert chart["reverseCategories"] is False
    lineage = _sheet(result, "_lineage")
    assert lineage["mode"] == "append" and lineage["hidden"] is True
    assert lineage["values"][0] == list(LINEAGE_COLUMNS)
    assert "opened_on" in lineage["values"][1][9]
    assert "<ACCOUNT_ID>" in lineage["values"][1][9]
    assert "HB-2.1" in lineage["values"][1][7]
    blob = json.dumps(result)
    assert not re.search(r"(?<!\d)\d{12}(?!\d)", blob)
    assert raw_promo_net_sales("PR-2602", W128_ID) > 0


def test_promo_calendar_lists_all_eight():
    result = run_governed("Show the promo calendar for all 8 promotions with a column chart")
    names = [row[0] for row in _sheet(result, "Promo Calendar")["values"][1:]]
    assert names[:8] == [promo.name for promo in PROMOS]
    assert result["charts"][0]["type"] == "COLUMN"
    assert _sheet(result, "Promo Calendar")["values"][1][3] == "=B2/C2-1"


def test_top_skus_are_ranked_with_a_bar_chart():
    result = run_governed("Top 12 produce SKUs by gross margin dollars with a bar chart")
    assert result["intent"] == "top_skus_performance"
    values = _sheet(result, "SKU Margin")["values"]
    names = [row[1] for row in values[1:13]]
    assert set(names) == REQUIRED_SKUS
    margins = []
    for row in values[1:13]:
        sales = _sourced_value(row[2])
        units = _sourced_value(row[3])
        cost = _sourced_value(row[4])
        margins.append(sales - units * cost)
        assert row[0] == "=ROW()-1"
        assert row[5].startswith("=D") and "*E" in row[5]
        assert row[6].startswith("=C") and "-F" in row[6]
    assert margins == sorted(margins, reverse=True)
    chart = result["charts"][0]
    assert chart["type"] == "BAR" and chart["reverseCategories"] is True
    assert chart["width"] == 760 and chart["height"] == 380
    assert "W-128" not in json.dumps(_sheet(result, "SKU Margin")["values"])


def test_monthly_revenue_and_shrink_trends():
    revenue = run_governed("18 month produce revenue trend from 2025-01 through 2026-06 with a line chart")
    assert revenue["intent"] == "monthly_trend"
    months = [row[0] for row in _sheet(revenue, "Revenue Trend")["values"][1:-1]]
    assert months[0] == "2025-01" and months[-1] == "2026-06" and len(months) == 18
    assert _sheet(revenue, "Revenue Trend")["values"][-1][1] == "=SUM(B2:B19)"
    assert revenue["charts"][0]["type"] == "LINE"
    shrink = run_governed("monthly shrink trend from 2025-01 to 2026-06")
    assert _sheet(shrink, "Shrink Trend")["values"][1][0] == "2025-01"
    assert shrink["charts"][0]["type"] == "LINE"


def test_shrink_yoy_regions_drivers_and_exceptions():
    result = run_governed("year over year shrink by region and store drivers")
    assert result["intent"] == "shrink_yoy"
    regions = [row[0] for row in _sheet(result, "Shrink YoY")["values"][1:5]]
    assert regions == ["Atlantic", "Central", "Mountain", "Pacific"]
    assert _sheet(result, "Shrink YoY")["values"][1][3] == "=C2/B2-1"
    drivers = [row[0] for row in _sheet(result, "Store Drivers")["values"][1:]]
    assert W128_ID not in " ".join(drivers)
    assert len(drivers) == 24
    exceptions = _sheet(result, "Exceptions")["values"][1:]
    assert any(row[1] == W128_ID and _sourced_value(row[6]) == 50 and row[4] == "2026-06" for row in exceptions)
    assert any(row[1] == W128_ID and _sourced_value(row[6]) == 20 and row[4] == "2026-05" for row in exceptions)
    lineage = _sheet(result, "_lineage")
    assert lineage["values"][0] == list(LINEAGE_COLUMNS)
    assert len(lineage["values"]) >= 4
    assert all(row[2] for row in lineage["values"][1:])


def test_hb21_removes_cedar_opening_from_june_totals():
    assert raw_month_metric("2026-06", "net_sales") > month_totals("2026-06", "net_sales")
    assert raw_promo_net_sales("PR-2602") > raw_promo_net_sales("PR-2602", W128_ID) > 0


def test_build_lineage_schema():
    state = {
        "applied_at_utc": "",
        "user_email": "",
        "as_of_utc": "2026-06-30T23:59:59Z",
        "steps": [
            {
                "step": "promo_performance",
                "target_tab": "Blueberry Bash",
                "as_of_utc": "2026-06-30T23:59:59Z",
                "row_count": 24,
                "handbook_rules": "HB-2.1,HB-2.2",
                "source": "daily_sales",
                "sql": "SELECT 1",
            }
        ],
    }
    write = build_lineage(state, "Blueberry Bash", "Blueberry Bash promo lift")
    assert write == {
        "sheet": "_lineage",
        "hidden": True,
        "mode": "append",
        "range": "A1",
        "values": [
            list(LINEAGE_COLUMNS),
            [
                "",
                "",
                "Blueberry Bash",
                "Blueberry Bash promo lift",
                "promo_performance",
                "2026-06-30T23:59:59Z",
                24,
                "HB-2.1,HB-2.2",
                "daily_sales",
                "SELECT 1",
            ],
        ],
    }


def test_handbook_covers_every_rule_id():
    text = (ROOT / "context" / "handbook" / "merchandising_ops_handbook.md").read_text(encoding="utf-8")
    for major, minor in ((1, 4), (2, 4), (3, 8), (4, 4)):
        for number in range(1, minor + 1):
            assert f"HB-{major}.{number}" in text
    assert "W-128" in text and "2026-05-11" in text


def test_runtime_module_wires_strands_and_agentcore():
    text = (ROOT / "agent" / "main.py").read_text(encoding="utf-8")
    assert "from bedrock_agentcore.runtime import BedrockAgentCoreApp" in text
    assert "from strands import Agent, tool" in text
    assert "from strands.models import BedrockModel" in text
    assert "BedrockAgentCoreApp()" in text
    assert "us.anthropic.claude-haiku-5-5" in text
    assert "def governed_workbook" in text
