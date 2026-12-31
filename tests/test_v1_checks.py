"""Offline checks for the V1 general code checks."""

from __future__ import annotations

from agent.v1_engine import clear_session_store, handle_v1_request
from agent.v1_policy import load_policy
from agent.v1_scope import exploratory_protected_columns
from agent import v1_engine
from reading_block import reading_block, with_reading
from test_v1_coverage import CoverageStub, GROCERY, _ledger, _metric_retrieve, _row, _sql


DATES = {
    "PR-2501": "2025-01-06",
    "PR-2502": "2025-03-03",
    "PR-2503": "2025-06-12",
    "PR-2504": "2025-08-04",
    "PR-2505": "2025-10-06",
    "PR-2601": "2026-03-02",
    "PR-2602": "2026-06-10",
    "PR-2603": "2026-04-06",
}


class DateStub(CoverageStub):
    def __init__(self, *args, dates=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.dates = DATES if dates is None else dates

    def execute_sql(self, statement, tables):
        if "start_date" in statement and list(tables) == ["promotions"]:
            self.sql_calls.append((statement, list(tables)))
            return [{"promo_id": key, "start_date": value} for key, value in self.dates.items()]
        return super().execute_sql(statement, tables)


def setup_function():
    clear_session_store()
    v1_engine._CATALOG_DATES = None


def _rows():
    return [
        _row("PR-2501", "Winter Citrus Push", margin=36041.04, margin_pct=0.31),
        _row("PR-2502", "Berry Burst Spring", margin=44621.51, margin_pct=0.355555),
        _row("PR-2504", "Avocado Fiesta", margin=33828.60, margin_pct=0.30),
        _row("PR-2505", "Apple Harvest Week", margin=48837.86, margin_pct=0.3667),
        _row("PR-2601", "Spring Greens", margin=43038.62, margin_pct=0.4),
        _row("PR-2602", "Blueberry Bash", margin=50502.57, margin_pct=0.388889),
        _row("PR-2603", "Grape Glow", margin=28682.33, margin_pct=0.344445),
    ]


def _stub(block, metric="gross_margin", dates=None):
    retrieve = _metric_retrieve(_sql(GROCERY, metric, "PR-2602"), metric)
    retrieve["answer"] = with_reading("Computed.", block)
    ledgers = [_ledger(item) for item in DATES]
    return DateStub(retrieve=retrieve, sql_rows=_rows(), ledger_rows=ledgers, dates=dates)


def _run(stub, prompt, role="finance_partner", history=None, session="c"):
    return handle_v1_request(
        {"prompt": prompt, "role": role, "history": history or [], "session_id": session, "user_email": "a@example.com"},
        stub,
    )


def test_completeness_keeps_listed_difference_and_ratio():
    block = reading_block(["PR-2504", "PR-2505"], ["gross_margin"], operation="difference, ratio")
    result = _run(_stub(block), "gap and ratio", session="comp1")
    assert result["decision"] == "ANSWER", result.get("message")
    assert "Difference:" in result["message"]
    assert "Ratio:" in result["message"]


def test_completeness_aggregate_is_included():
    block = reading_block(["PR-2504", "PR-2505"], ["gross_margin"], operation="average, total")
    result = _run(_stub(block), "average and total", session="comp2")
    assert result["decision"] == "ANSWER", result.get("message")
    assert "Average:" in result["message"]
    assert "Total:" in result["message"]


def test_completeness_rank_count_limits_official_items():
    block = reading_block(
        ["PR-2504", "PR-2505", "PR-2601"],
        ["gross_margin"],
        operation="rank",
        rank_order="high_to_low",
        extra_lines=["rank_count: 1"],
    )
    result = _run(_stub(block), "top one", session="comp3")
    assert result["decision"] == "ANSWER", result.get("message")
    writes = [item for item in result.get("writes") or [] if item.get("sheet") != "_lineage"]
    assert len(writes[0]["values"]) - 1 == 1


def test_existence_unknown_period_stops_or_asks():
    block = reading_block(["PR-2505"], ["sales_lift"], extra_lines=["requested_period: other"])
    result = _run(_stub(block, "sales_lift"), "named period", role="finance_partner", session="per1")
    assert result["decision"] in {"STOP", "ASK"}, result.get("message")
    assert result["decision"] != "ANSWER"


def test_existence_unclear_period_asks():
    block = reading_block(["PR-2502", "PR-2602"], ["sales_lift"], operation="compare", extra_lines=["requested_period: unclear"])
    result = _run(_stub(block, "sales_lift"), "unclear period", role="merchandising_analyst", session="per2")
    assert result["decision"] == "ASK", result.get("message")


def test_existence_year_not_in_catalog_dates_stops():
    block = reading_block(["PR-2505"], ["sales_lift"], extra_lines=["requested_period: 2024"])
    result = _run(_stub(block, "sales_lift"), "year", session="per3")
    assert result["decision"] == "STOP", result.get("message")


def test_existence_item_missing_from_catalog_dates_stops():
    dates = dict(DATES)
    dates.pop("PR-2505")
    block = reading_block(["PR-2505"], ["sales_lift"], extra_lines=["requested_period: 2025"])
    result = _run(_stub(block, "sales_lift", dates=dates), "item", session="per4")
    assert result["decision"] == "STOP", result.get("message")


def test_existence_item_absent_from_query_stops():
    block = reading_block(["PR-2505"], ["sales_lift"])
    stub = _stub(block, "sales_lift")
    stub.sql_rows = [row for row in stub.sql_rows if row["promo_id"] != "PR-2505"]
    result = _run(stub, "item", session="per5")
    assert result["decision"] == "STOP", result.get("message")


def test_replacement_keeps_items_listed_again():
    first = reading_block(["PR-2505", "PR-2601"], ["gross_margin_percent"], operation="compare")
    stub = _stub(first, "gross_margin_percent")
    first_result = _run(stub, "apple and spring", session="rep")
    assert first_result["decision"] == "ANSWER", first_result.get("message")
    stub.retrieve_result = _metric_retrieve(_sql(GROCERY, "gross_margin_percent", "PR-2504"), "gross_margin_percent")
    stub.retrieve_result["answer"] = with_reading(
        "Rank.",
        reading_block(
            ["PR-2504", "PR-2505", "PR-2601"],
            ["gross_margin_percent"],
            operation="rank",
            rank_order="high_to_low",
            extra_lines=["items_followup: replace", "metrics_followup: keep", "refers_to: latest"],
        ),
    )
    result = _run(
        stub,
        "rank avocado, apple, and spring",
        history=[{"role": "user", "content": "apple and spring"}],
        session="rep",
    )
    assert result["decision"] == "ANSWER", result.get("message")
    items = (result.get("checked_reading") or {}).get("items") or []
    assert set(items) == {"PR-2504", "PR-2505", "PR-2601"}, items


def test_uncertain_reference_asks():
    first = reading_block(["PR-2502"], ["gross_margin_percent"])
    stub = _stub(first, "gross_margin_percent")
    assert _run(stub, "berry burst", role="merchandising_analyst", session="ref")["decision"] == "ANSWER"
    stub.retrieve_result["answer"] = with_reading(
        "Next.",
        reading_block(
            ["PR-2602"],
            ["gross_margin_percent"],
            extra_lines=["items_followup: replace", "metrics_followup: keep", "refers_to: latest"],
        ),
    )
    assert _run(stub, "blueberry", role="merchandising_analyst", history=[{"role": "user", "content": "berry burst"}], session="ref")["decision"] == "ANSWER"
    stub.retrieve_result["answer"] = with_reading(
        "Which.",
        reading_block(
            ["PR-2602"],
            ["gross_margin"],
            extra_lines=[
                "items_followup: keep",
                "metrics_followup: replace",
                "refers_to: latest",
                "followup: replace",
                "item_reference: unclear",
            ],
        ),
    )
    result = _run(
        stub,
        "the berry one I forget",
        role="merchandising_analyst",
        history=[{"role": "user", "content": "berry burst"}, {"role": "user", "content": "blueberry"}],
        session="ref",
    )
    assert result["decision"] == "ASK", result.get("message")


def test_reference_position_resolves_from_session_list():
    first = reading_block(["PR-2502"], ["gross_margin"])
    stub = _stub(first)
    assert _run(stub, "berry burst", session="pos")["decision"] == "ANSWER"
    stub.retrieve_result["answer"] = with_reading(
        "Next.",
        reading_block(["PR-2602"], ["gross_margin"], extra_lines=["items_followup: replace", "refers_to: latest"]),
    )
    assert _run(stub, "blueberry", history=[{"role": "user", "content": "berry burst"}], session="pos")["decision"] == "ANSWER"
    stub.retrieve_result["answer"] = with_reading(
        "Earlier.",
        reading_block(
            ["PR-2602"],
            ["gross_margin"],
            extra_lines=["items_followup: keep", "metrics_followup: keep", "refers_to: latest", "item_reference: 1"],
        ),
    )
    result = _run(stub, "the first one", history=[{"role": "user", "content": "berry burst"}, {"role": "user", "content": "blueberry"}], session="pos")
    assert result["decision"] == "ANSWER", result.get("message")
    assert (result.get("checked_reading") or {}).get("items") == ["PR-2502"]


def test_mixed_rank_by_dimension_does_not_return_official_item_ranking():
    block = reading_block(
        ["PR-2505", "PR-2601"],
        ["gross_margin"],
        operation="rank",
        breakdown="store",
        rank_order="high_to_low",
        extra_lines=["request_kind: mixed"],
    )
    result = _run(_stub(block), "rank stores", session="only")
    assert result["decision"] != "ANSWER", (result.get("decision"), result.get("message"))
    assert "Official part:" not in str(result.get("message") or "")


def test_metric_cross_check_asks_when_named_metric_is_left_out():
    block = reading_block(["PR-2505"], ["sales_lift"])
    result = _run(_stub(block, "sales_lift"), "Apple Harvest Week gross margin", session="met")
    assert result["decision"] == "ASK", result.get("message")


def test_finance_exploratory_margin_percent_is_allowed():
    from agent.v1_access import check_executed
    sql = (
        'SELECT "pr"."sku_id", SUM("d"."net_sales") AS "net_sales", '
        '(SUM("d"."net_sales") - SUM("d"."units") * MIN("pr"."unit_cost")) / NULLIF(SUM("d"."net_sales"), 0) AS "gross_margin_percent" '
        'FROM "daily_sales" "d" JOIN "products" "pr" ON "pr"."sku_id" = "d"."sku_id" GROUP BY "pr"."sku_id"'
    )
    rows = [{"sku_id": "A", "net_sales": 10, "gross_margin_percent": 0.2}]
    assert check_executed(sql, rows, "finance_partner", False) == ""
    assert check_executed(sql, rows, "merchandising_analyst", False) != ""


def test_shared_rulebook_allows_merchandising_regional_sales():
    from agent.v1_access import check_executed
    sql = 'SELECT "d"."region", ROUND(SUM("d"."net_sales"), 2) AS "net_sales" FROM "daily_sales" "d" GROUP BY "d"."region"'
    rows = [{"region": "Pacific", "net_sales": 10}]
    assert check_executed(sql, rows, "merchandising_analyst", False) == ""
    margin = (
        'SELECT "d"."region", SUM("d"."net_sales") - SUM("d"."units") * MIN("pr"."unit_cost") AS "gross_margin" '
        'FROM "daily_sales" "d" JOIN "products" "pr" ON "pr"."sku_id" = "d"."sku_id" GROUP BY "d"."region"'
    )
    assert check_executed(margin, [{"region": "Pacific", "gross_margin": 3}], "merchandising_analyst", False) != ""
    pacific = "SELECT " + '"d"."region", SUM("d"."net_sales") AS "net_sales" FROM "daily_sales" "d" WHERE "d"."region" = ' + "'Pacific'" + ' GROUP BY "d"."region"'
    assert check_executed(pacific, [{"region": "Pacific", "net_sales": 10}], "store_ops", False) == ""
    outside = 'SELECT "d"."region", SUM("d"."net_sales") AS "net_sales" FROM "daily_sales" "d" GROUP BY "d"."region"'
    assert check_executed(outside, [{"region": "Atlantic", "net_sales": 10}], "store_ops", False) != ""


def test_add_reference_keeps_listed_items():
    first = reading_block(["PR-2501"], ["sales_lift"])
    stub = _stub(first, "sales_lift")
    assert _run(stub, "Winter Citrus Push sales lift", session="addref")["decision"] == "ANSWER"
    stub.retrieve_result["answer"] = with_reading(
        "Both.",
        reading_block(
            ["PR-2501", "PR-2502"],
            ["sales_lift"],
            operation="compare",
            extra_lines=["items_followup: add", "metrics_followup: keep", "refers_to: latest", "item_reference: 1"],
        ),
    )
    result = _run(
        stub,
        "Include Berry Burst Spring as well, and compare the two promotions on sales lift.",
        history=[{"role": "user", "content": "Winter Citrus Push sales lift"}],
        session="addref",
    )
    assert result["decision"] == "ANSWER", result.get("message")
    assert set((result.get("checked_reading") or {}).get("items") or []) == {"PR-2501", "PR-2502"}
