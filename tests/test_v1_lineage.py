"""Official V1 writes append a hidden _lineage row that agrees with the N() note."""

from __future__ import annotations

from agent.catalog import LINEAGE_COLUMNS
from reading_block import reading_block, with_reading
from test_v1_coverage import (
    GROCERY,
    CoverageStub,
    _ledger,
    _metric_retrieve,
    _row,
    _run,
    _sql,
)


def _lineage(result):
    return [item for item in result.get("writes") or [] if item.get("sheet") == "_lineage"]


def _official_writes(result):
    return [item for item in result.get("writes") or [] if item.get("sheet") != "_lineage"]


def _note(cell):
    inner = cell[cell.index('+N("') + 4 : cell.rfind('")')]
    return [part.strip() for part in inner.split("|")]


def _assert_row_agrees(row, write, prompt):
    cell = write["values"][1][1]
    note = _note(cell)
    assert row["source"] == note[0].split(":", 1)[1].strip()
    assert row["step"] == note[1]
    assert row["handbook_rules"] == note[3]
    assert row["as_of_utc"] == note[4]
    assert note[-1] == "_lineage"
    assert row["prompt"] == prompt
    assert row["target_tab"] == write["sheet"]
    assert row["row_count"] == len(write["values"]) - 1
    assert row["sql"]
    assert "<ACCOUNT_ID>" in row["sql"]
    assert row["applied_at_utc"] == ""
    assert row["user_email"] == ""


def test_official_write_appends_lineage_matching_note(monkeypatch):
    sql = _sql(GROCERY, "sales_lift", "PR-2602")
    stub = CoverageStub(
        retrieve=_metric_retrieve(sql),
        sql_rows=[_row("PR-2602", "Blueberry Bash")],
        ledger_rows=[_ledger("PR-2602")],
    )
    prompt = "Blueberry Bash sales lift"
    result = _run(stub, prompt, monkeypatch=monkeypatch)
    assert result["decision"] == "ANSWER"
    official = _official_writes(result)
    lineage = _lineage(result)
    assert len(official) == 1
    assert len(lineage) == 1
    write = lineage[0]
    assert write["hidden"] is True
    assert write["mode"] == "append"
    assert write["values"][0] == list(LINEAGE_COLUMNS)
    assert len(write["values"]) == 2
    row = dict(zip(LINEAGE_COLUMNS, write["values"][1]))
    _assert_row_agrees(row, official[0], prompt)
    assert row["sql"] == result["sql"]
    assert row["step"] == "sales_lift"


def test_two_official_metrics_get_one_lineage_row_each(monkeypatch):
    sql = _sql(GROCERY, "sales_lift", "PR-2602")
    retrieve = _metric_retrieve(sql)
    retrieve["answer"] = with_reading(
        "Both metrics.",
        reading_block(["PR-2602"], ["sales_lift", "gross_margin"]),
    )
    stub = CoverageStub(
        retrieve=retrieve,
        sql_rows=[_row("PR-2602", "Blueberry Bash")],
        ledger_rows=[_ledger("PR-2602")],
    )
    prompt = "Blueberry Bash sales lift and gross margin"
    result = _run(stub, prompt, monkeypatch=monkeypatch)
    assert result["decision"] == "ANSWER", result.get("message")
    official = _official_writes(result)
    lineage = _lineage(result)
    assert len(official) == 2
    assert len(lineage) == 1
    rows = [dict(zip(LINEAGE_COLUMNS, item)) for item in lineage[0]["values"][1:]]
    assert len(rows) == 2
    for row, write in zip(rows, official):
        _assert_row_agrees(row, write, prompt)
    assert {row["step"] for row in rows} == {"sales_lift", "gross_margin"}
    assert rows[0]["sql"] != rows[1]["sql"]


def test_mixed_official_part_gets_lineage_and_exploratory_does_not(monkeypatch):
    sql = _sql(GROCERY, "sales_lift", "PR-2602")
    retrieve = _metric_retrieve(sql)
    retrieve["answer"] = with_reading(
        "Lift and region.",
        reading_block(
            ["PR-2602"],
            ["sales_lift"],
            operation="single",
            unanswered="other",
            extra_lines=["request_kind: mixed"],
        ),
    )
    stub = CoverageStub(
        retrieve=retrieve,
        sql_rows=[_row("PR-2602", "Blueberry Bash")],
        ledger_rows=[_ledger("PR-2602")],
    )
    prompt = "Blueberry Bash sales lift and sales lift by region"
    result = _run(stub, prompt, role="finance_partner", monkeypatch=monkeypatch)
    assert result["decision"] == "ANSWER", (result.get("decision"), result.get("message"))
    official = _official_writes(result)
    lineage = _lineage(result)
    assert official
    assert len(lineage) == 1
    rows = lineage[0]["values"][1:]
    assert len(rows) == len(official)
    for raw, write in zip(rows, official):
        _assert_row_agrees(dict(zip(LINEAGE_COLUMNS, raw)), write, prompt)


def test_exploratory_ask_and_denied_write_no_lineage(monkeypatch):
    denied = _run(CoverageStub(), "Blueberry Bash sales lift", role="intern", monkeypatch=monkeypatch)
    assert denied["decision"] == "DENIED"
    assert not _lineage(denied)
    assert not denied.get("writes")

    stub = CoverageStub(
        retrieve=_metric_retrieve(_sql(GROCERY, "sales_lift", "PR-2602")),
        sql_rows=[_row("PR-2602", "Blueberry Bash")],
        ledger_rows=[_ledger("PR-2602")],
    )
    stub.retrieve_result["answer"] = with_reading(
        "Lift.",
        reading_block(["PR-2602"], ["sales_lift"], operation="breakdown", breakdown="product"),
    )
    exploratory = _run(stub, "Blueberry Bash sales lift by product", monkeypatch=monkeypatch)
    assert exploratory["decision"] == "EXPLORATORY"
    assert not _lineage(exploratory)
    assert not exploratory.get("writes")

    stub.retrieve_result["answer"] = with_reading(
        "Unclear.",
        reading_block(["PR-2602"], ["sales_lift"], extra_lines=["item_identification: PR-2602=unclear", "candidates: PR-2602, PR-2603"]),
    )
    asked = _run(stub, "Blueberry Bash sales lift", monkeypatch=monkeypatch)
    assert asked["decision"] == "ASK", (asked.get("decision"), asked.get("message"))
    assert not _lineage(asked)
    assert not asked.get("writes")
