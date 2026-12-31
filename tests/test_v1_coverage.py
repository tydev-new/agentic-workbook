"""Offline coverage tests for V1. The stub reproduces live AWS Context shapes."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

from agent.v1_context import set_client
from agent.v1_engine import handle_v1_request
from agent.v1_policy import load_policy
from agent.v1_sql import bind_subject_sql
from context_api import check_engine_execute, check_engine_retrieve, check_engine_search
from reading_block import reading_block, with_reading

ROOT = Path(__file__).resolve().parents[1]
GROCERY = load_policy(ROOT / "context" / "v1" / "policy.json")
LIBRARY_PATH = ROOT / "tests" / "fixtures" / "library" / "policy.json"
LIBRARY = load_policy(LIBRARY_PATH)


class CoverageStub:
    def __init__(self, retrieve=None, sql_rows=None, ledger_rows=None):
        self.retrieve_result = retrieve if retrieve is not None else {}
        self.sql_rows = sql_rows or []
        self.ledger_rows = ledger_rows or []
        self.retrieve_calls = 0
        self.search_calls = 0
        self.sql_calls = []

    def retrieve(self, messages):
        check_engine_retrieve(messages)
        self.retrieve_calls += 1
        return self.retrieve_result

    def execute_sql(self, statement, tables):
        check_engine_execute(statement, tables)
        self.sql_calls.append((statement, list(tables)))
        if any("ledger" in name for name in tables):
            ledgers = list(self.ledger_rows)
            keyed = [row for row in ledgers if any(str(value) and str(value) in statement for key, value in row.items() if str(key).endswith("_id"))]
            return keyed or ledgers
        rows = list(self.sql_rows)
        keyed = [row for row in rows if any(str(value) and str(value) in statement for key, value in row.items() if str(key).endswith("_id"))]
        return keyed or rows

    def search(self, query, node_type, max_results=20):
        check_engine_search(query, node_type, max_results)
        self.search_calls += 1
        return []


def _sql(policy, metric_id, subject_id):
    spec = policy["templates"][metric_id]
    return bind_subject_sql(spec["sql"], [subject_id], policy, [item["id"] for item in policy["subjects"]["catalog"]])


def _lookup_retrieve(answer="Catalog lookup finished."):
    return {
        "answer": answer,
        "retrievedContext": [
            {
                "nodeId": "query:catalog",
                "summary": "promo_id\tpromo_name\nPR-2501\tWinter Citrus Push\nPR-2602\tBlueberry Bash\nPR-2603\tGrape Glow",
                "properties": {"sourceQuery": {"stringValue": "SELECT promo_id, promo_name FROM promotions"}},
            }
        ],
        "citations": [],
    }


def _metric_retrieve(sql, metric_id="sales_lift", items=None, operation="single", excluded=None, rank_order="none"):
    default_items = ["LB-101"] if metric_id == "hold_fill_rate" else ["PR-2602"]
    block = reading_block(items or default_items, [metric_id], operation=operation, excluded=excluded, rank_order=rank_order)
    return {
        "answer": with_reading("Computed from the verified query.", block),
        "retrievedContext": [
            {
                "nodeId": "query:1",
                "summary": "",
                "properties": {"sourceQuery": {"stringValue": sql}},
            },
            {
                "nodeId": f"metric:{metric_id}",
                "properties": {"metricId": {"stringValue": metric_id}},
            },
        ],
        "citations": [{"references": [{"nodeId": f"metric:{metric_id}"}]}],
    }


def _row(promo_id, name, lift=0.27, sales=4860.09, margin=1200.0, margin_pct=0.25):
    return {
        "promo_id": promo_id,
        "promo_name": name,
        "promo_sales": sales,
        "baseline_sales": 3826.84,
        "sales_lift": lift,
        "promo_units": 100,
        "unit_cost": 1.2,
        "gross_margin": margin,
        "gross_margin_percent": margin_pct,
        "promo_days": 14,
        "baseline_days": 14,
    }


def _ledger(promo_id, sales=4860.09):
    return {"promo_id": promo_id, "ledger_net_sales": sales, "as_of_utc": "2026-06-30T23:59:59Z"}


def _run(stub, prompt, role="merchandising_analyst", history=None, policy_path=None, monkeypatch=None):
    if monkeypatch is not None and policy_path is not None:
        monkeypatch.setenv("POLICY_PATH", str(policy_path))
    set_client(stub)
    try:
        return handle_v1_request({"prompt": prompt, "role": role, "history": history or []}, stub)
    finally:
        set_client(None)


def test_partial_name_does_not_use_catalog_lookup(monkeypatch):
    stub = CoverageStub(
        retrieve=_lookup_retrieve(),
        sql_rows=[_row("PR-2501", "Winter Citrus Push"), _row("PR-2602", "Blueberry Bash")],
        ledger_rows=[_ledger("PR-2501"), _ledger("PR-2602")],
    )
    # The reading, not a catalog lookup or a spelling rule, names the item.
    stub.retrieve_result = _metric_retrieve(_sql(GROCERY, "sales_lift", "PR-2602"))
    result = _run(stub, "Bluebery Bash sales lift", monkeypatch=monkeypatch)
    assert result["decision"] == "ANSWER"
    assert "Blueberry Bash" in result["message"]


def test_follow_up_keeps_earlier_item_and_compare_adds_the_new_one(monkeypatch):
    sql = _sql(GROCERY, "sales_lift", "PR-2602")
    stub = CoverageStub(
        retrieve=_metric_retrieve(sql),
        sql_rows=[_row("PR-2602", "Blueberry Bash", 0.27), _row("PR-2603", "Grape Glow", 0.11, sales=2000.00)],
        ledger_rows=[_ledger("PR-2602"), _ledger("PR-2603", 2000.00)],
    )
    follow = _run(
        stub,
        "same sales lift please",
        history=[{"role": "user", "content": "Blueberry Bash sales lift"}],
        monkeypatch=monkeypatch,
    )
    assert follow["decision"] == "ANSWER"
    assert follow["preview"]["value"] == 0.27
    assert "Blueberry Bash" in follow["message"]
    stub.retrieve_result = _metric_retrieve(sql, items=["PR-2602", "PR-2603"], operation="compare")
    stub.retrieve_result["answer"] = with_reading(
        "Computed from the verified query.",
        reading_block(["PR-2602", "PR-2603"], ["sales_lift"], operation="compare", followup="add"),
    )
    compare = _run(
        stub,
        "compare that with Grape Glow",
        history=[{"role": "user", "content": "Blueberry Bash sales lift"}],
        monkeypatch=monkeypatch,
    )
    assert compare["decision"] == "ANSWER"
    assert "Computed compare" in compare["message"]
    assert "Blueberry Bash" in compare["message"]
    assert "Grape Glow" in compare["message"]


def test_percent_marker_and_negated_dollar_metric(monkeypatch):
    sql = _sql(GROCERY, "gross_margin_percent", "PR-2602")
    stub = CoverageStub(
        retrieve=_metric_retrieve(sql, "gross_margin_percent"),
        sql_rows=[_row("PR-2602", "Blueberry Bash")],
        ledger_rows=[_ledger("PR-2602")],
    )
    percent = _run(stub, "Blueberry Bash gross margin %", monkeypatch=monkeypatch)
    assert percent["decision"] == "ANSWER"
    assert percent["metric"] == "gross_margin_percent"
    rate = _run(stub, "Blueberry Bash gross margin rate", monkeypatch=monkeypatch)
    assert rate["metric"] == "gross_margin_percent"
    negated = _run(stub, "Blueberry Bash gross margin percent, not the dollars", monkeypatch=monkeypatch)
    assert negated["decision"] == "ANSWER"
    assert negated["metric"] == "gross_margin_percent"


def test_exclusion_drops_named_item(monkeypatch):
    sql = _sql(GROCERY, "sales_lift", "PR-2602")
    rows = [_row(item["id"], item["name"], 0.10 + index * 0.01, sales=1000.00 + index) for index, item in enumerate(GROCERY["subjects"]["catalog"])]
    ledgers = [_ledger(item["id"], 1000.00 + index) for index, item in enumerate(GROCERY["subjects"]["catalog"])]
    stub = CoverageStub(
        retrieve=_metric_retrieve(sql, items="all", excluded=["PR-2603"], operation="rank", rank_order="high_to_low"),
        sql_rows=rows,
        ledger_rows=ledgers,
    )
    result = _run(stub, "rank sales lift for every catalog item except Grape Glow", monkeypatch=monkeypatch)
    assert result["decision"] == "ANSWER"
    assert "Computed rank" in result["message"]
    assert "Excluded: Grape Glow" in result["message"]
    assert "Blueberry Bash" in result["message"]


def test_ambiguous_item_asks(monkeypatch):
    stub = CoverageStub(
        retrieve={"answer": with_reading("Which item?", reading_block(["PR-2602"], ["sales_lift"], ambiguous="which item")), "retrievedContext": _lookup_retrieve()["retrievedContext"]},
        sql_rows=[_row("PR-2602", "Blueberry Bash")],
        ledger_rows=[_ledger("PR-2602")],
    )
    result = _run(stub, "Berry Bash sales lift", monkeypatch=monkeypatch)
    assert result["decision"] == "ASK"
    assert result["preview"] is None


def test_breakdown_and_unofficial_column_are_not_official_totals(monkeypatch):
    stub = CoverageStub(
        retrieve=_metric_retrieve(_sql(GROCERY, "gross_margin", "PR-2602"), "gross_margin"),
        sql_rows=[_row("PR-2602", "Blueberry Bash")],
        ledger_rows=[_ledger("PR-2602")],
    )
    stub.retrieve_result = _metric_retrieve(_sql(GROCERY, "gross_margin", "PR-2602"), "gross_margin")
    stub.retrieve_result["answer"] = with_reading("Margin.", reading_block(["PR-2602"], ["gross_margin"], operation="breakdown", breakdown="region"))
    region = _run(stub, "Blueberry Bash gross margin by region", role="finance_partner", monkeypatch=monkeypatch)
    assert region["decision"] == "EXPLORATORY"
    stub.retrieve_result["answer"] = with_reading("Lift.", reading_block(["PR-2602"], ["sales_lift"], operation="breakdown", breakdown="product"))
    # The previous query still contains restricted margin data, which merchandising cannot explore.
    blocked = _run(stub, "Blueberry Bash sales lift by product", monkeypatch=monkeypatch)
    assert blocked["decision"] == "DENIED"
    stub.retrieve_result = _metric_retrieve(_sql(GROCERY, "sales_lift", "PR-2602"), "sales_lift")
    stub.retrieve_result["answer"] = with_reading("Lift.", reading_block(["PR-2602"], ["sales_lift"], operation="breakdown", breakdown="product"))
    product = _run(stub, "Blueberry Bash sales lift by product", monkeypatch=monkeypatch)
    assert product["decision"] == "EXPLORATORY"
    assert all("unit_cost" not in row and "gross_margin" not in row for row in product["exploratory"]["rows"])
    stub.retrieve_result = {
        "answer": with_reading("Net sales.", reading_block(["PR-2602"], "none")),
        "retrievedContext": [
            {"nodeId": "query:1", "summary": "", "properties": {"sourceQuery": {"stringValue": "SELECT promo_id, net_sales FROM daily_sales"}}},
        ],
    }
    column = _run(stub, "Blueberry Bash net sales", monkeypatch=monkeypatch)
    assert column["decision"] == "EXPLORATORY"
    stub.retrieve_result["answer"] = with_reading("Margin.", reading_block(["PR-2602"], ["gross_margin"], operation="breakdown", breakdown="region"))
    denied = _run(stub, "Blueberry Bash gross margin by region", role="merchandising_analyst", monkeypatch=monkeypatch)
    shown = str(denied.get("exploratory") or {}) + str(denied.get("message") or "")
    assert denied["decision"] == "DENIED" or ("gross_margin" not in shown and "unit_cost" not in shown)
    assert stub.retrieve_calls == 5


def test_official_region_breakdown_setting(monkeypatch, tmp_path):
    policy = deepcopy(GROCERY)
    policy["dimensions"][0]["official"] = True
    policy["dimensions"][0]["official_roles"] = ["finance_partner"]
    policy["dimensions"][0]["template"] = "gross_margin"
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(policy), encoding="utf-8")
    stub = CoverageStub(
        retrieve=_metric_retrieve(_sql(GROCERY, "gross_margin", "PR-2602"), "gross_margin"),
        sql_rows=[_row("PR-2602", "Blueberry Bash")],
        ledger_rows=[_ledger("PR-2602")],
    )
    stub.retrieve_result["answer"] = with_reading("Margin.", reading_block(["PR-2602"], ["gross_margin"], operation="breakdown", breakdown="region"))
    official = _run(stub, "Blueberry Bash gross margin by region", role="finance_partner", policy_path=path, monkeypatch=monkeypatch)
    assert official["decision"] == "EXPLORATORY"
    assert official["preview"] is None
    exploratory_policy = deepcopy(GROCERY)
    path2 = tmp_path / "policy_exploratory.json"
    path2.write_text(json.dumps(exploratory_policy), encoding="utf-8")
    stub.retrieve_result["answer"] = with_reading("Margin.", reading_block(["PR-2602"], ["gross_margin"], operation="breakdown", breakdown="region"))
    exploratory = _run(stub, "Blueberry Bash gross margin by region", role="finance_partner", policy_path=path2, monkeypatch=monkeypatch)
    assert exploratory["decision"] == "EXPLORATORY"


def test_unsupported_parts_are_not_ignored(monkeypatch):
    stub = CoverageStub(
        retrieve=_metric_retrieve(_sql(GROCERY, "sales_lift", "PR-2602")),
        sql_rows=[_row("PR-2602", "Blueberry Bash")],
        ledger_rows=[_ledger("PR-2602")],
    )
    stub.retrieve_result["answer"] = with_reading("ROI.", reading_block(["PR-2602"], "other"))
    roi = _run(stub, "Blueberry Bash ROI", monkeypatch=monkeypatch)
    assert roi["decision"] == "STOP"
    stub.retrieve_result["answer"] = with_reading("Year.", reading_block(["PR-2602"], ["sales_lift"], period="other"))
    year = _run(stub, "Blueberry Bash sales lift in 2024", monkeypatch=monkeypatch)
    assert year["decision"] == "STOP"
    stub.retrieve_result["answer"] = with_reading("Advice.", reading_block(["PR-2602"], ["sales_lift"], advice="yes"))
    repeat = _run(stub, "should we repeat Blueberry Bash", monkeypatch=monkeypatch)
    assert repeat["decision"] == "STOP"
    assert repeat["preview"] is None
    stores = _run(stub, "ranking stores for Blueberry Bash sales lift", monkeypatch=monkeypatch)
    assert stores["decision"] != "ANSWER"
    assert stores["decision"] != "EXPLORATORY"


def test_no_query_or_unavailable_is_not_official(monkeypatch):
    empty = CoverageStub(
        retrieve={"answer": with_reading("I could not run a query.", reading_block(["PR-2602"], ["sales_lift"])), "retrievedContext": []},
        sql_rows=[_row("PR-2602", "Blueberry Bash")],
        ledger_rows=[_ledger("PR-2602")],
    )
    # Official SQL now comes from the approved template, not from a recorded agent query.
    none = _run(empty, "Blueberry Bash sales lift", monkeypatch=monkeypatch)
    assert none["decision"] == "ANSWER"
    missing = CoverageStub(retrieve={"answer": with_reading("The requested data is missing from the tables.", reading_block(["PR-2602"], ["sales_lift"])), "retrievedContext": []})
    stopped = _run(missing, "Blueberry Bash sales lift", monkeypatch=monkeypatch)
    assert stopped["decision"] == "STOP"


def test_role_denial_before_any_context_call(monkeypatch):
    stub = CoverageStub(retrieve=_metric_retrieve(_sql(GROCERY, "gross_margin", "PR-2602"), "gross_margin"))
    denied = _run(stub, "Blueberry Bash gross margin", role="store_ops", monkeypatch=monkeypatch)
    assert denied["decision"] == "DENIED"
    stub.retrieve_result = _metric_retrieve(_sql(LIBRARY, "hold_fill_rate", "LB-101"), "hold_fill_rate")
    clerk = _run(
        stub,
        "Summer Reading hold fill rate",
        role="branch_clerk",
        policy_path=LIBRARY_PATH,
        monkeypatch=monkeypatch,
    )
    assert clerk["decision"] == "DENIED"


def test_library_partial_follow_up_and_breakdown(monkeypatch):
    sql = bind_subject_sql(
        LIBRARY["templates"]["hold_fill_rate"]["sql"],
        ["LB-101"],
        LIBRARY,
        [item["id"] for item in LIBRARY["subjects"]["catalog"]],
    )
    stub = CoverageStub(
        retrieve={
            "answer": "Computed from the verified query.",
            "retrievedContext": [
                {
                    "nodeId": "query:1",
                    "summary": "campaign_id\tcampaign_name\nLB-101\tSummer Reading\nLB-103\tSummer Stories",
                    "properties": {"sourceQuery": {"stringValue": "SELECT campaign_id, campaign_name FROM campaigns"}},
                }
            ],
        },
        sql_rows=[
            {
                "campaign_id": "LB-101",
                "campaign_name": "Summer Reading",
                "holds_filled": 81,
                "holds_placed": 100,
                "checkouts": 400,
                "hold_fill_rate": 0.81,
                "campaign_days": 21,
            }
        ],
        ledger_rows=[{"campaign_id": "LB-101", "ledger_checkouts": 400, "as_of_utc": "2026-06-30T23:59:59Z"}],
    )
    stub.retrieve_result = _metric_retrieve(sql, "hold_fill_rate")
    partial = _run(stub, "Sumer Reading hold fill rate", role="librarian", policy_path=LIBRARY_PATH, monkeypatch=monkeypatch)
    assert partial["decision"] == "DENIED"
    stub.retrieve_result = _metric_retrieve(sql, "hold_fill_rate")
    follow = _run(
        stub,
        "same hold fill rate",
        role="librarian",
        history=[{"role": "user", "content": "Summer Reading hold fill rate"}],
        policy_path=LIBRARY_PATH,
        monkeypatch=monkeypatch,
    )
    assert follow["decision"] == "DENIED"
    stub.retrieve_result["answer"] = with_reading("Rate.", reading_block(["LB-101"], ["hold_fill_rate"], operation="breakdown", breakdown="branch"))
    branch = _run(stub, "Summer Reading hold fill rate by branch", role="librarian", policy_path=LIBRARY_PATH, monkeypatch=monkeypatch)
    assert branch["decision"] == "DENIED"


def test_preview_keeps_sourced_value_cell(monkeypatch):
    stub = CoverageStub(
        retrieve=_metric_retrieve(_sql(GROCERY, "sales_lift", "PR-2602")),
        sql_rows=[_row("PR-2602", "Blueberry Bash")],
        ledger_rows=[_ledger("PR-2602")],
    )
    result = _run(stub, "Blueberry Bash sales lift", monkeypatch=monkeypatch)
    cell = result["writes"][0]["values"][1][1]
    assert isinstance(cell, str) and cell.startswith("=") and '+N("' in cell
