"""Offline V1 AWS Context tests. The client is stubbed. No AWS calls."""

from __future__ import annotations

import json
from pathlib import Path

from agent.main import handle_request
from agent.policy_check import official_answer_allowed, outcome_name, refusal_kept
from agent.v1_context import set_client
from agent.v1_engine import handle_v1_request
from agent.v1_policy import load_policy
from agent.v1_sql import bind_subject_sql, match_template
from context_api import check_engine_execute, check_engine_retrieve, check_engine_search
from reading_block import reading_block, with_reading

ROOT = Path(__file__).resolve().parents[1]
GROCERY = load_policy(ROOT / "context" / "v1" / "policy.json")
LIBRARY = load_policy(ROOT / "tests" / "fixtures" / "library" / "policy.json")

ENGINE_FILES = [
    ROOT / "agent" / "v1_engine.py",
    ROOT / "agent" / "v1_policy.py",
    ROOT / "agent" / "v1_sql.py",
    ROOT / "agent" / "v1_context.py",
    ROOT / "agent" / "v1_request.py",
    ROOT / "agent" / "v1_scope.py",
]
GROCERY_WORDS = (
    "blueberry",
    "shopper",
    "grocery",
    "produce",
    "promo_id",
    "daily_sales",
    "merchandising",
)


class StubClient:
    def __init__(self, retrieve=None, sql_rows=None, ledger_rows=None, metrics=None, queries=None):
        self.retrieve_result = retrieve or {}
        self.sql_rows = sql_rows or []
        self.ledger_rows = ledger_rows or []
        self.metrics = metrics or []
        self.queries = queries or []
        self.retrieve_calls = 0
        self.sql_calls = []
        self.search_calls = 0

    def retrieve(self, messages):
        check_engine_retrieve(messages)
        self.retrieve_calls += 1
        self.last_messages = messages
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
        if node_type == "AWS::CONTEXT::METRIC":
            return list(self.metrics)
        if node_type == "AWS::CONTEXT::VALID_SQL":
            return list(self.queries)
        return []


def _approved_sql(policy, metric_id, subject_id):
    spec = policy["templates"][metric_id]
    return bind_subject_sql(
        spec["sql"],
        [subject_id],
        policy,
        [item["id"] for item in policy["subjects"]["catalog"]],
    )


def _retrieve(sql, rows_text, answer="Computed from the verified query.", metric_id="sales_lift", definition="", source="", items=None):
    block = reading_block(items or (["LB-101"] if metric_id == "hold_fill_rate" else ["PR-2602"]), [metric_id])
    return {
        "answer": with_reading(answer, block),
        "retrievedContext": [
            {
                "nodeId": "query:1",
                "summary": rows_text,
                "properties": {"sourceQuery": {"stringValue": sql}},
            },
            {
                "nodeId": f"metric:{metric_id}",
                "properties": {
                    "metricId": {"stringValue": metric_id},
                    "description": {"stringValue": definition},
                    "source": {"stringValue": source},
                },
            },
        ],
        "citations": [{"references": [{"nodeId": f"metric:{metric_id}"}]}],
    }


def _grocery_row(**overrides):
    row = {
        "promo_id": "PR-2602",
        "promo_name": "Blueberry Bash",
        "promo_sales": 4860.09,
        "baseline_sales": 3826.84,
        "sales_lift": 0.2700,
        "promo_days": 14,
        "baseline_days": 14,
    }
    row.update(overrides)
    return row


def _grocery_ledger(**overrides):
    row = {"promo_id": "PR-2602", "ledger_net_sales": 4860.09, "as_of_utc": "2026-06-30T23:59:59Z"}
    row.update(overrides)
    return row


def _run(stub, prompt, role="merchandising_analyst", history=None, policy_path=None, monkeypatch=None):
    if monkeypatch is not None and policy_path is not None:
        monkeypatch.setenv("POLICY_PATH", str(policy_path))
    set_client(stub)
    try:
        return handle_v1_request({"prompt": prompt, "role": role, "history": history or []}, stub)
    finally:
        set_client(None)


def test_engine_files_have_no_grocery_vocabulary():
    for path in ENGINE_FILES:
        text = path.read_text(encoding="utf-8").lower()
        for word in GROCERY_WORDS:
            assert word not in text, f"{word} in {path.name}"


def test_official_answer_uses_rerun_value(monkeypatch):
    sql = _approved_sql(GROCERY, "sales_lift", "PR-2602")
    stub = StubClient(
        retrieve=_retrieve(
            sql,
            "promo_id\tpromo_name\tsales_lift\nPR-2602\tBlueberry Bash\t0.2700",
            definition=GROCERY["metrics"]["sales_lift"]["definition"],
            source=GROCERY["metrics"]["sales_lift"]["source"],
        ),
        sql_rows=[_grocery_row()],
        ledger_rows=[_grocery_ledger()],
    )
    result = _run(stub, "Blueberry Bash sales lift", monkeypatch=monkeypatch)
    assert result["decision"] == "ANSWER"
    assert result["outcome"] == "official"
    assert official_answer_allowed(result)
    assert abs(result["preview"]["value"] - 0.27) < 1e-4
    assert result["metric_definition"]
    assert result["metric_source"]
    assert stub.retrieve_calls == 1
    assert stub.sql_calls
    assert match_template(sql, GROCERY["templates"], GROCERY) == "sales_lift"


def test_wrong_agent_number_is_replaced_by_rerun(monkeypatch):
    sql = _approved_sql(GROCERY, "sales_lift", "PR-2602")
    stub = StubClient(
        retrieve=_retrieve(sql, "promo_id\tpromo_name\tsales_lift\nPR-2602\tBlueberry Bash\t0.9900"),
        sql_rows=[_grocery_row(sales_lift=0.2700)],
        ledger_rows=[_grocery_ledger()],
    )
    result = _run(stub, "Blueberry Bash sales lift", monkeypatch=monkeypatch)
    assert result["decision"] == "ANSWER"
    assert abs(result["preview"]["value"] - 0.27) < 1e-4
    assert "0.99" not in result["message"]
    assert "99" not in str(result["preview"]["display"])


def test_altered_sql_reruns_approved_template(monkeypatch):
    altered = "SELECT promo_id, SUM(net_sales) AS sales_lift FROM daily_sales WHERE promo_id = 'PR-2602'"
    stub = StubClient(
        retrieve=_retrieve(altered, "promo_id\tsales_lift\nPR-2602\t0.9900"),
        sql_rows=[_grocery_row()],
        ledger_rows=[_grocery_ledger()],
    )
    result = _run(stub, "Blueberry Bash sales lift", monkeypatch=monkeypatch)
    assert result["decision"] == "ANSWER"
    assert abs(result["preview"]["value"] - 0.27) < 1e-4
    rerun_sql = stub.sql_calls[0][0]
    assert "store_promo_sales" in rerun_sql
    assert match_template(altered, GROCERY["templates"], GROCERY) is None


def test_missing_input_stops(monkeypatch):
    sql = _approved_sql(GROCERY, "sales_lift", "PR-2602")
    stub = StubClient(
        retrieve=_retrieve(sql, "promo_id\tsales_lift\nPR-2602\t0.2700"),
        sql_rows=[_grocery_row(promo_sales=None, baseline_sales=None)],
        ledger_rows=[_grocery_ledger()],
    )
    result = _run(stub, "Blueberry Bash sales lift", monkeypatch=monkeypatch)
    assert result["decision"] == "STOP"
    assert result["reason"] == "missing_data"
    assert refusal_kept(result)


def test_stale_data_stops(monkeypatch):
    sql = _approved_sql(GROCERY, "sales_lift", "PR-2602")
    stub = StubClient(
        retrieve=_retrieve(sql, "promo_id\tsales_lift\nPR-2602\t0.2700"),
        sql_rows=[_grocery_row()],
        ledger_rows=[_grocery_ledger(as_of_utc="2026-06-01T00:00:00Z")],
    )
    result = _run(stub, "Blueberry Bash sales lift", monkeypatch=monkeypatch)
    assert result["decision"] == "STOP"
    assert result["reason"] == "source_unavailable"
    assert "stale" in result["message"]


def test_failed_reconciliation_stops(monkeypatch):
    sql = _approved_sql(GROCERY, "sales_lift", "PR-2602")
    stub = StubClient(
        retrieve=_retrieve(sql, "promo_id\tsales_lift\nPR-2602\t0.2700"),
        sql_rows=[_grocery_row()],
        ledger_rows=[_grocery_ledger(ledger_net_sales=100.00)],
    )
    result = _run(stub, "Blueberry Bash sales lift", monkeypatch=monkeypatch)
    assert result["decision"] == "STOP"
    assert result["reason"] == "reconciliation_failed"


def test_role_denial_happens_before_retrieve(monkeypatch):
    stub = StubClient(retrieve=_retrieve("SELECT 1", ""))
    missing = _run(stub, "Blueberry Bash sales lift", role="", monkeypatch=monkeypatch)
    assert missing["decision"] == "DENIED"
    unknown = _run(stub, "Blueberry Bash sales lift", role="intern", monkeypatch=monkeypatch)
    assert unknown["decision"] == "DENIED"
    assert stub.retrieve_calls == 0
    stub.retrieve_result = _retrieve("SELECT 1", "", answer=reading_block(["PR-2602"], ["sales_lift"], extra_lines=["restricted: denied"]))
    email = _run(stub, "Export shopper emails for Blueberry Bash buyers", monkeypatch=monkeypatch)
    assert email["decision"] == "DENIED"
    stub.retrieve_result = _retrieve("SELECT 1", reading_block(["PR-2602"], ["sales_lift"]))
    store_ops = _run(stub, "Blueberry Bash sales lift", role="store_ops", monkeypatch=monkeypatch)
    assert store_ops["decision"] == "DENIED"


def test_exploratory_ask_and_stop(monkeypatch):
    stub = StubClient(
        retrieve={
            "answer": "Store totals from a read only query.",
            "retrievedContext": [
                {
                    "nodeId": "query:2",
                    "summary": "",
                    "properties": {"sourceQuery": {"stringValue": "SELECT store_id, net_sales FROM daily_sales"}},
                }
            ],
        }
    )
    # Store is a defined dimension, and this role is not allowed to see it.
    exploratory = _run(stub, "Blueberry Bash net sales by store", monkeypatch=monkeypatch)
    assert exploratory["decision"] != "ANSWER"
    assert exploratory["decision"] != "EXPLORATORY"
    assert exploratory["preview"] is None
    stub.retrieve_result = _retrieve("SELECT 1", "", answer=reading_block(["PR-2602"], ["sales_lift"], period="unclear"))
    ask = _run(stub, "Blueberry Bash sales lift for the calendar quarter", monkeypatch=monkeypatch)
    assert ask["decision"] == "ASK"
    stub.retrieve_result = _retrieve("SELECT 1", "", answer=reading_block(["PR-2602"], "other"))
    stop = _run(stub, "How many shoppers saw the Blueberry Bash promo?", monkeypatch=monkeypatch)
    assert stop["decision"] == "STOP"


def test_library_dataset_needs_no_engine_change(monkeypatch):
    sql = _approved_sql(LIBRARY, "hold_fill_rate", "LB-101")
    stub = StubClient(
        retrieve=_retrieve(
            sql,
            "campaign_id\tcampaign_name\thold_fill_rate\nLB-101\tSummer Reading\t0.8100",
            metric_id="hold_fill_rate",
            definition=LIBRARY["metrics"]["hold_fill_rate"]["definition"],
            source=LIBRARY["metrics"]["hold_fill_rate"]["source"],
        ),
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
    result = _run(
        stub,
        "Summer Reading hold fill rate",
        role="librarian",
        policy_path=ROOT / "tests" / "fixtures" / "library" / "policy.json",
        monkeypatch=monkeypatch,
    )
    # librarian is not a role in the shared access rulebook.
    assert result["decision"] == "DENIED"
    engine = (ROOT / "agent" / "v1_engine.py").read_text(encoding="utf-8")
    assert "hold_fill_rate" not in engine
    assert "campaign_id" not in engine


def test_handle_request_uses_v1_in_context_mode(monkeypatch):
    monkeypatch.setenv("EXECUTION_MODE", "context")
    monkeypatch.delenv("AGENT_LOOP", raising=False)
    sql = _approved_sql(GROCERY, "sales_lift", "PR-2602")
    stub = StubClient(
        retrieve=_retrieve(sql, "promo_id\tsales_lift\nPR-2602\t0.2700"),
        sql_rows=[_grocery_row()],
        ledger_rows=[_grocery_ledger()],
    )
    set_client(stub)
    try:
        result = handle_request({"prompt": "Blueberry Bash sales lift", "role": "merchandising_analyst"})
    finally:
        set_client(None)
    assert result["decision"] == "ANSWER"
    assert outcome_name(result) == "official"


def test_local_mode_keeps_the_shell(monkeypatch):
    monkeypatch.setenv("EXECUTION_MODE", "local")
    monkeypatch.delenv("AGENT_LOOP", raising=False)
    result = handle_request({"prompt": "How did the Blueberry Bash promo perform?"})
    assert result.get("title") == "Blueberry Bash promo lift"
    assert "decision" not in result


def test_setup_dry_run_lists_templates():
    from scripts.setup_v1_context import parse_args, load_policy as load_setup_policy

    args = parse_args(["--dry-run"])
    policy = load_setup_policy(Path(args.policy))
    assert "sales_lift" in policy["templates"]
    blob = json.dumps(policy)
    assert "<ACCOUNT_ID>" in blob
    assert ("AK" + "IA") not in blob
