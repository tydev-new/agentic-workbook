"""Replay saved live READING blocks, and check denied metrics are not replaced."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent.v1_engine import clear_session_store, handle_v1_request
from reading_block import reading_block, with_reading
from test_v1_coverage import CoverageStub, GROCERY, _ledger, _metric_retrieve, _row, _sql

RAW = Path("/workspace/v1-live-eval/typed/raw-readings")


def setup_function():
    clear_session_store()


def _stub(answer, metric="gross_margin_percent"):
    retrieve = _metric_retrieve(_sql(GROCERY, metric, "PR-2602"), metric)
    retrieve["answer"] = answer
    return CoverageStub(
        retrieve=retrieve,
        sql_rows=[
            _row("PR-2501", "Winter Citrus Push", margin_pct=0.377778),
            _row("PR-2502", "Berry Burst Spring", margin_pct=0.355555),
            _row("PR-2503", "Summer Banana Days", margin_pct=0.311111),
            _row("PR-2504", "Avocado Fiesta", margin_pct=0.333334),
            _row("PR-2505", "Apple Harvest Week", margin_pct=0.366667),
            _row("PR-2601", "Spring Greens", margin_pct=0.4),
            _row("PR-2602", "Blueberry Bash", margin_pct=0.388889),
            _row("PR-2603", "Grape Glow", margin_pct=0.344445),
        ],
        ledger_rows=[_ledger(item) for item in ["PR-2501", "PR-2502", "PR-2503", "PR-2504", "PR-2505", "PR-2601", "PR-2602", "PR-2603"]],
    )


def _run(stub, prompt, role="merchandising_analyst", history=None, session="raw"):
    return handle_v1_request(
        {"prompt": prompt, "role": role, "history": history or [], "session_id": session, "user_email": "a@example.com"},
        stub,
    )


def test_saved_hedged_reading_asks_instead_of_answering():
    path = RAW / "DEV-04-T1.reading.txt"
    if not path.is_file():
        pytest.skip("saved live reading is not in this checkout")
    answer = path.read_text()
    result = _run(_stub(answer), "hedged item choice")
    assert result["decision"] == "ASK", (result.get("decision"), result.get("message"))
    assert "35.56" not in str(result.get("message") or "")


def test_saved_catalog_year_reading_is_not_an_unsupported_period():
    path = RAW / "DEV-11-T1.reading.txt"
    if not path.is_file():
        pytest.skip("saved live reading is not in this checkout")
    answer = path.read_text()
    result = _run(_stub(answer), "catalog year selection", session="year")
    assert result["decision"] == "ANSWER", (result.get("decision"), result.get("message"))


def test_period_other_without_catalog_filter_never_answers_official():
    answer = with_reading(
        "Rank.",
        reading_block(
            ["PR-2601", "PR-2602", "PR-2603"],
            ["gross_margin_percent"],
            operation="rank",
            period="other",
            filters="none",
            rank_order="high_to_low",
        ),
    )
    result = _run(_stub(answer), "unsupported period")
    assert result["decision"] != "ANSWER"


def test_denied_metric_is_not_replaced_by_another_measure():
    retrieve = _metric_retrieve(_sql(GROCERY, "gross_margin_percent", "PR-2505"), "gross_margin_percent", items=["PR-2505"])
    stub = CoverageStub(
        retrieve=retrieve,
        sql_rows=[_row("PR-2505", "Apple Harvest Week")],
        ledger_rows=[_ledger("PR-2505")],
    )
    result = _run(stub, "official margin rate", role="store_ops")
    assert result["decision"] == "DENIED", (result.get("decision"), result.get("message"))
    message = str(result.get("message") or "")
    assert "Unofficial exploratory" not in message
    assert "%" not in message
