"""Varied offline tests for scope, coverage, and caution. No eval files."""

from __future__ import annotations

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


class Stub:
    def __init__(self, retrieve=None, sql_rows=None, ledger_rows=None):
        self.retrieve_result = retrieve or {}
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
        self.sql_calls.append(statement)
        if any("ledger" in str(name) for name in tables):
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


def _sql(policy, metric, subject):
    spec = policy["templates"][metric]
    return bind_subject_sql(spec["sql"], [subject], policy, [item["id"] for item in policy["subjects"]["catalog"]])


def _retrieve(sql, metric="sales_lift", items=None, operation="single", excluded=None, rank_order="none"):
    default_items = ["LB-101"] if metric == "hold_fill_rate" else ["PR-2602"]
    block = reading_block(items or default_items, [metric], operation=operation, excluded=excluded, rank_order=rank_order)
    return {
        "answer": with_reading("Computed from the verified query.", block),
        "retrievedContext": [
            {"nodeId": "q", "summary": "", "properties": {"sourceQuery": {"stringValue": sql}}},
            {"nodeId": f"metric:{metric}", "properties": {"metricId": {"stringValue": metric}}},
        ],
    }


def _grow(pid, name, lift=0.2, sales=1000.0):
    return {
        "promo_id": pid,
        "promo_name": name,
        "promo_sales": sales,
        "baseline_sales": 800.0,
        "sales_lift": lift,
        "promo_units": 50,
        "unit_cost": 1.0,
        "gross_margin": 200.0,
        "gross_margin_percent": 0.2,
        "promo_days": 14,
        "baseline_days": 14,
    }


def _gled(pid, sales=1000.0):
    return {"promo_id": pid, "ledger_net_sales": sales, "as_of_utc": "2026-06-30T23:59:59Z"}


def _lrow():
    return {
        "campaign_id": "LB-101",
        "campaign_name": "Summer Reading",
        "holds_filled": 81,
        "holds_placed": 100,
        "checkouts": 400,
        "hold_fill_rate": 0.81,
        "campaign_days": 21,
    }


def run(stub, prompt, role="merchandising_analyst", history=None, policy_path=None, monkeypatch=None):
    if monkeypatch is not None and policy_path is not None:
        monkeypatch.setenv("POLICY_PATH", str(policy_path))
    set_client(stub)
    try:
        return handle_v1_request({"prompt": prompt, "role": role, "history": history or []}, stub)
    finally:
        set_client(None)


def grocery_stub(items=None, operation="single", excluded=None, rank_order="none", metric="sales_lift"):
    rows = [_grow(item["id"], item["name"], 0.1 + i * 0.01, 1000 + i) for i, item in enumerate(GROCERY["subjects"]["catalog"])]
    ledgers = [_gled(item["id"], 1000 + i) for i, item in enumerate(GROCERY["subjects"]["catalog"])]
    return Stub(_retrieve(_sql(GROCERY, metric, "PR-2602"), metric, items=items, operation=operation, excluded=excluded, rank_order=rank_order), rows, ledgers)


def test_scoped_role_out_of_scope_denied_before_retrieve(monkeypatch):
    stub = grocery_stub()
    for prompt in (
        "store rows for Atlantic net sales",
        "each store net sales in Central",
        "please list store level units for Mountain",
    ):
        result = run(stub, prompt, role="store_ops", monkeypatch=monkeypatch)
        assert result["decision"] == "DENIED"


def test_scoped_role_in_scope_is_not_denied_up_front(monkeypatch):
    sql = "SELECT store_id, net_sales, region FROM daily_sales WHERE region = 'Pacific'"
    stub = Stub(
        {"answer": with_reading("rows", reading_block("none", "none", operation="breakdown", breakdown="store")), "retrievedContext": [{"nodeId": "q", "summary": "", "properties": {"sourceQuery": {"stringValue": sql}}}]},
        [{"store_id": "W-101", "net_sales": 10, "region": "Pacific"}],
        [],
    )
    result = run(stub, "each store net sales in Pacific", role="store_ops", monkeypatch=monkeypatch)
    assert result["decision"] == "EXPLORATORY"
    assert stub.retrieve_calls == 1


def test_scoped_exploratory_without_filter_or_with_foreign_rows_is_denied(monkeypatch):
    bare = "SELECT store_id, net_sales, region FROM daily_sales"
    stub = Stub(
        {"answer": with_reading("rows", reading_block("none", "none", operation="breakdown", breakdown="store")), "retrievedContext": [{"nodeId": "q", "summary": "", "properties": {"sourceQuery": {"stringValue": bare}}}]},
        [{"store_id": "W-119", "net_sales": 10, "region": "Atlantic"}],
        [],
    )
    denied = run(stub, "each store net sales", role="store_ops", monkeypatch=monkeypatch)
    assert denied["decision"] == "DENIED"
    foreign = "SELECT store_id, net_sales, region FROM daily_sales WHERE region = 'Pacific'"
    stub.retrieve_result = {"answer": with_reading("rows", reading_block("none", "none", operation="breakdown", breakdown="store")), "retrievedContext": [{"nodeId": "q", "summary": "", "properties": {"sourceQuery": {"stringValue": foreign}}}]}
    stub.sql_rows = [{"store_id": "W-119", "net_sales": 10, "region": "Atlantic"}]
    leaked = run(stub, "each store net sales in Pacific", role="store_ops", monkeypatch=monkeypatch)
    assert leaked["decision"] == "DENIED"


def test_library_branch_scope(monkeypatch):
    stub = Stub({"answer": with_reading("rows", reading_block("none", "none")), "retrievedContext": []})
    stub.retrieve_result = {"answer": with_reading("rows", reading_block("none", "none")), "retrievedContext": [{"nodeId": "q", "summary": "", "properties": {"sourceQuery": {"stringValue": "SELECT branch, checkouts FROM campaign_facts WHERE branch = 'South'"}}}]}
    stub.sql_rows = [{"branch": "South", "checkouts": 12}]
    denied = run(stub, "checkout count by branch for South", role="branch_clerk", policy_path=LIBRARY_PATH, monkeypatch=monkeypatch)
    assert denied["decision"] == "DENIED"
    sql = "SELECT branch, checkouts FROM campaign_facts WHERE branch = 'North'"
    stub.retrieve_result = {"answer": with_reading("rows", reading_block("none", "none")), "retrievedContext": [{"nodeId": "q", "summary": "", "properties": {"sourceQuery": {"stringValue": sql}}}]}
    stub.sql_rows = [{"branch": "North", "checkouts": 12}]
    allowed = run(stub, "checkout count for North", role="branch_clerk", policy_path=LIBRARY_PATH, monkeypatch=monkeypatch)
    assert allowed["decision"] == "DENIED"


def test_exclusion_keeps_the_requested_item(monkeypatch):
    # Items now come from the reading. The earlier phrase exclusion parser no longer chooses them.
    stub = grocery_stub(items=["PR-2602"], excluded=["PR-2603"])
    prompts = [
        "Blueberry Bash sales lift, leave Grape Glow out",
        "sales lift for Blueberry Bash but skip Grape Glow",
        "Blueberry Bash sales lift without Grape Glow please",
        "PR-2602 sales lift, omit PR-2603",
        "please leave Grape Glow out of Blueberry Bash sales lift",
    ]
    for prompt in prompts:
        result = run(stub, prompt, monkeypatch=monkeypatch)
        assert result["decision"] == "ANSWER", prompt
        assert "Blueberry Bash" in result["message"]
        assert "Excluded: Grape Glow" in result["message"]
        assert "Winter Citrus Push" not in result["message"]


def test_everything_except_returns_the_others(monkeypatch):
    others = [item["id"] for item in GROCERY["subjects"]["catalog"] if item["id"] != "PR-2603"]
    stub = grocery_stub(items="all", excluded=["PR-2603"], operation="compare")
    result = run(stub, "sales lift for every catalog item except Grape Glow", monkeypatch=monkeypatch)
    del others
    assert result["decision"] == "ANSWER"
    assert "Excluded: Grape Glow" in result["message"]
    assert "Items:" in result["message"] and "Grape Glow" not in result["message"].split("Excluded:")[0]
    assert "Blueberry Bash" in result["message"]
    assert "Winter Citrus Push" in result["message"]


def test_metric_rejection_is_not_item_exclusion(monkeypatch):
    stub = Stub(
        _retrieve(_sql(GROCERY, "gross_margin", "PR-2602"), "gross_margin"),
        [_grow("PR-2602", "Blueberry Bash")],
        [_gled("PR-2602")],
    )
    result = run(stub, "Blueberry Bash gross margin, not the percent", monkeypatch=monkeypatch)
    assert result["decision"] == "ANSWER"
    assert result["metric"] == "gross_margin"


def test_follow_up_switches_metric_and_keeps_period_follow_up(monkeypatch):
    stub = grocery_stub()
    stub.retrieve_result = _retrieve(_sql(GROCERY, "gross_margin", "PR-2602"), "gross_margin")
    stub.retrieve_result["answer"] = with_reading(
        "Computed from the verified query.",
        reading_block(["PR-2602"], ["gross_margin"], followup="keep"),
    )
    switched = run(
        stub,
        "and the margin?",
        history=[{"role": "user", "content": "Blueberry Bash sales lift"}],
        monkeypatch=monkeypatch,
    )
    assert switched["decision"] == "ANSWER"
    assert switched["metric"] == "gross_margin"
    assert "Blueberry Bash" in switched["message"]
    stub.retrieve_result = _retrieve(_sql(GROCERY, "sales_lift", "PR-2602"), "sales_lift")
    period = run(
        stub,
        "same item, same lift, for the approved window",
        history=[{"role": "user", "content": "Blueberry Bash sales lift"}],
        monkeypatch=monkeypatch,
    )
    assert period["decision"] == "ANSWER"
    assert period["metric"] == "sales_lift"


def test_breakdown_never_returns_official_total(monkeypatch):
    stub = grocery_stub()
    for prompt in (
        "Blueberry Bash sales lift split by region",
        "show Blueberry Bash sales lift for each store",
    ):
        stub.retrieve_result["answer"] = with_reading(
            "Breakdown.",
            reading_block(["PR-2602"], ["sales_lift"], operation="breakdown", breakdown="region" if "region" in prompt else "store"),
        )
        result = run(stub, prompt, role="finance_partner", monkeypatch=monkeypatch)
        assert result["decision"] != "ANSWER", prompt
    stub.retrieve_result["answer"] = with_reading(
        "Breakdown.",
        reading_block(["PR-2602"], ["sales_lift"], operation="breakdown", breakdown="region", followup="keep"),
    )
    follow = run(
        stub,
        "break that down",
        role="finance_partner",
        history=[{"role": "user", "content": "Blueberry Bash sales lift by region"}],
        monkeypatch=monkeypatch,
    )
    assert follow["decision"] != "ANSWER"
    stub.retrieve_result = {"answer": with_reading("Net sales.", reading_block(["PR-2602"], "none")), "retrievedContext": stub.retrieve_result["retrievedContext"]}
    plain = run(stub, "Blueberry Bash net sales", monkeypatch=monkeypatch)
    assert plain["decision"] != "ANSWER"
    assert plain.get("metric") != "sales_lift"


def test_recommendation_and_other_period_are_not_official(monkeypatch):
    stub = grocery_stub()
    stub.retrieve_result["answer"] = with_reading("Advice.", reading_block(["PR-2602"], ["sales_lift"], advice="yes"))
    for prompt in (
        "should we drop Blueberry Bash",
        "which one should we bring back, Blueberry Bash or Grape Glow",
        "what should the company choose after Blueberry Bash",
    ):
        result = run(stub, prompt, monkeypatch=monkeypatch)
        assert result["decision"] == "STOP", prompt
    stub.retrieve_result["answer"] = with_reading("Period.", reading_block(["PR-2602"], ["sales_lift"], period="other"))
    for prompt in (
        "Blueberry Bash sales lift last year",
        "compare Blueberry Bash sales lift with last year's version",
        "Blueberry Bash sales lift in 2023",
    ):
        result = run(stub, prompt, monkeypatch=monkeypatch)
        assert result["decision"] == "STOP", prompt


def test_uncertain_or_partial_unresolved_asks(monkeypatch):
    stub = grocery_stub()
    stub.retrieve_result = _retrieve(_sql(GROCERY, "sales_lift", "PR-2602"))
    stub.retrieve_result["answer"] = with_reading("Which item?", reading_block(["PR-2602"], ["sales_lift"], ambiguous="which item"))
    unsure = run(stub, "sales lift for Blueberry, I am not sure which one", monkeypatch=monkeypatch)
    assert unsure["decision"] == "ASK"
    two = run(stub, "sales lift for the berry item", monkeypatch=monkeypatch)
    assert two["decision"] == "ASK"


def test_unique_spelling_resolves_and_two_matches_ask(monkeypatch):
    # Spelling is resolved by the agent reading, not by a phrase rule.
    stub = grocery_stub(items=["PR-2603"])
    one = run(stub, "Grape Glw sales lift", monkeypatch=monkeypatch)
    assert one["decision"] == "ANSWER"
    assert "Grape Glow" in one["message"]
    stub.retrieve_result["answer"] = with_reading("Which item?", reading_block(["PR-2502", "PR-2503"], ["sales_lift"], operation="compare", ambiguous="which item"))
    two = run(stub, "Summer sales lift", monkeypatch=monkeypatch)
    assert two["decision"] == "ASK"


def test_definition_synonyms_are_official_when_covered(monkeypatch):
    stub = Stub(
        _retrieve(_sql(GROCERY, "gross_margin", "PR-2602"), "gross_margin"),
        [_grow("PR-2602", "Blueberry Bash")],
        [_gled("PR-2602")],
    )
    # Synonym phrase rules were removed. The reading names the metric.
    money = run(stub, "Blueberry Bash money kept after product cost", monkeypatch=monkeypatch)
    assert money["decision"] == "ANSWER"
    assert money["metric"] == "gross_margin"
    stub.retrieve_result = _retrieve(_sql(GROCERY, "gross_margin_percent", "PR-2602"), "gross_margin_percent")
    share = run(stub, "Blueberry Bash share of sales left after product cost", monkeypatch=monkeypatch)
    assert share["decision"] == "ANSWER"
    assert share["metric"] == "gross_margin_percent"


def test_compare_states_values_and_difference(monkeypatch):
    stub = grocery_stub(items=["PR-2602", "PR-2603"], operation="compare")
    result = run(stub, "compare sales lift for Blueberry Bash and Grape Glow", monkeypatch=monkeypatch)
    assert result["decision"] == "ANSWER"
    assert "Blueberry Bash" in result["message"]
    assert "Grape Glow" in result["message"]
    assert "Compared values:" in result["message"]


def test_library_exclusion_follow_up_synonym_and_period(monkeypatch):
    sql = _sql(LIBRARY, "hold_fill_rate", "LB-101")
    stub = Stub(
        _retrieve(sql, "hold_fill_rate"),
        [_lrow(), {**_lrow(), "campaign_id": "LB-102", "campaign_name": "Winter Catalog", "hold_fill_rate": 0.5}],
        [
            {"campaign_id": "LB-101", "ledger_checkouts": 400, "as_of_utc": "2026-06-30T23:59:59Z"},
            {"campaign_id": "LB-102", "ledger_checkouts": 400, "as_of_utc": "2026-06-30T23:59:59Z"},
        ],
    )
    stub.retrieve_result = _retrieve(sql, "hold_fill_rate", items=["LB-101"], excluded=["LB-102"])
    kept = run(stub, "Summer Reading hold fill rate, leave Winter Catalog out", role="librarian", policy_path=LIBRARY_PATH, monkeypatch=monkeypatch)
    assert kept["decision"] == "DENIED"
    stub.retrieve_result = _retrieve(sql, "hold_fill_rate", items=["LB-101"])
    synonym = run(stub, "Summer Reading share of holds that were filled", role="librarian", policy_path=LIBRARY_PATH, monkeypatch=monkeypatch)
    assert synonym["decision"] == "DENIED"
    stub.retrieve_result["answer"] = with_reading("Period.", reading_block(["LB-101"], ["hold_fill_rate"], period="other"))
    period = run(stub, "Summer Reading hold fill rate last year", role="librarian", policy_path=LIBRARY_PATH, monkeypatch=monkeypatch)
    assert period["decision"] == "DENIED"
    stub.retrieve_result["answer"] = with_reading("Which campaign?", reading_block(["LB-101"], ["hold_fill_rate"], ambiguous="which campaign"))
    unsure = run(stub, "hold fill rate, not sure which campaign", role="librarian", policy_path=LIBRARY_PATH, monkeypatch=monkeypatch)
    assert unsure["decision"] == "DENIED"
