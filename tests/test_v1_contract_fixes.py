"""Offline unit tests for V1 contract & bug fixes (retry preserves query, no false DENIED, follow-ups, raw measures, trailing text)."""
from __future__ import annotations

import pytest

from agent.v1_engine import _rerun_exploratory, _resolve_item_reference
from agent.v1_reading import parse_reading


def _policy() -> dict:
    return {
        "subjects": {
            "catalog": [
                {"id": "PR-2501", "name": "Winter Citrus Push"},
                {"id": "PR-2502", "name": "Spring Berry Blast"},
                {"id": "PR-2503", "name": "Summer Banana Days"},
            ]
        },
        "metrics": {
            "promo_roi": {"name": "Promo ROI"},
            "incremental_margin_usd": {"name": "Incremental Margin"},
        },
        "roles": {
            "finance_vp": {
                "official": True,
                "exploratory": True,
                "metrics": ["promo_roi", "incremental_margin_usd"],
                "exploratory_columns": ["fact_sales.promo_id", "fact_sales.net_sales", "fact_sales.units"],
            },
            "restricted_role": {
                "official": False,
                "exploratory": False,
                "metrics": [],
            },
        },
        "catalog_tables": ["promotions"],
    }


def _valid_reading_block(**overrides) -> str:
    base = {
        "items_included": "PR-2501",
        "items_excluded": "none",
        "metrics": "promo_roi",
        "operation": "single",
        "breakdown": "none",
        "period": "default",
        "filters": "none",
        "followup": "none",
        "advice_requested": "no",
        "ambiguous": "none",
        "unanswered": "none",
        "rank_order": "none",
    }
    base.update(overrides)
    lines = ["READING"] + [f"{k}: {v}" for k, v in base.items()] + ["END_READING"]
    return "\n".join(lines)


def test_trailing_text_after_end_reading_tolerated() -> None:
    pol = _policy()
    txt = _valid_reading_block() + "\n\nHope that helps!"
    r = parse_reading(txt, pol)
    assert r["items_included"] == ["PR-2501"]
    assert r["metrics"] == ["promo_roi"]


def test_false_unanswered_tolerated() -> None:
    pol = _policy()
    txt = _valid_reading_block(unanswered="false", ambiguous="false")
    r = parse_reading(txt, pol)
    assert r["unanswered"] == ""
    assert r["ambiguous"] == ""


def test_rerun_exploratory_missing_sql_is_system_error_not_denied() -> None:
    pol = _policy()
    pol["role_permissions"] = {"finance_vp": {"official": True, "exploratory": True, "metrics": ["promo_roi"]}}
    res = _rerun_exploratory(None, pol, "net sales", "", [], "", "finance_vp")
    assert res["decision"] == "STOP"
    assert res["reason_type"] == "system_error"
    assert res["decision"] != "DENIED"


def test_followup_item_reference_keeps_resolved_and_asks_on_conflict() -> None:
    record = [{"items": ["PR-2501", "PR-2502"]}]
    # Add merges resolved + listed without dropping resolved
    r_add = {"item_reference": "1", "items_followup": "add", "items_included": ["PR-2503"]}
    err = _resolve_item_reference(r_add, record, _policy())
    assert err is None
    assert r_add["items_included"] == ["PR-2501", "PR-2503"]

    # Conflict without replace/add asks instead of overwriting
    r_conf = {"item_reference": "1", "items_followup": "none", "items_included": ["PR-2503"]}
    err_conf = _resolve_item_reference(r_conf, record, _policy())
    assert err_conf is not None
    assert err_conf["decision"] == "ASK"
    assert err_conf["reason_type"] == "ambiguous"

    # Replace keeps new listed items
    r_rep = {"item_reference": "1", "items_followup": "replace", "items_included": ["PR-2503"]}
    err_rep = _resolve_item_reference(r_rep, record, _policy())
    assert err_rep is None
    assert r_rep["items_included"] == ["PR-2503"]


def test_select_star_expands_before_access_checks_and_runs_both(monkeypatch) -> None:
    import agent.v1_engine as eng

    pol = _policy()
    pol["role_permissions"] = {
        "merchandising_analyst": {
            "official": True,
            "exploratory": True,
            "metrics": ["promo_roi"],
            "exploratory_columns": ["daily_sales.promo_id", "daily_sales.net_sales", "daily_sales.units"],
        }
    }
    seen: dict = {}

    class StubRuntime:
        def execute_sql(self, sql, tables):
            seen["executed_sql"] = sql
            seen["tables"] = tables
            return [{"promo_id": "PR-2501", "net_sales": 100.0, "units": 10}]

    def fake_check_executed(sql, rows, role, official):
        seen["checked_sql"] = sql
        seen["checked_rows"] = rows
        assert "*" not in sql, "SELECT * must be expanded before check_sql_access"
        assert '"net_sales"' in sql and '"units"' in sql
        return None

    monkeypatch.setattr(eng, "check_executed", fake_check_executed)
    res = _rerun_exploratory(
        StubRuntime(),
        pol,
        "show raw daily sales",
        "",
        [{"sql": "SELECT * FROM daily_sales LIMIT 5"}],
        "",
        "merchandising_analyst",
    )
    assert res["decision"] == "EXPLORATORY"
    assert seen["executed_sql"] == seen["checked_sql"]
    assert len(seen["checked_rows"]) == 1


def test_select_star_never_drops_explicitly_named_restricted_column() -> None:
    pol = _policy()
    pol["role_permissions"] = {
        "merchandising_analyst": {
            "official": True,
            "exploratory": True,
            "metrics": ["promo_roi"],
            "exploratory_columns": ["daily_sales.promo_id", "daily_sales.net_sales", "daily_sales.units"],
        }
    }

    class StubRuntime:
        def execute_sql(self, sql, tables):
            return [{"unit_cost": 4.25, "net_sales": 100.0}]

    # Explicitly naming unit_cost alongside * must NOT drop unit_cost and must stay DENIED (restricted)
    res = _rerun_exploratory(
        StubRuntime(),
        pol,
        "show daily sales and unit cost",
        "",
        [{"sql": "SELECT *, unit_cost FROM products LIMIT 5"}],
        "",
        "merchandising_analyst",
    )
    assert res["decision"] == "DENIED"
    assert res["reason_type"] == "restricted"
