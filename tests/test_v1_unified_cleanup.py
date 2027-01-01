"""Offline unit tests for unified V1/V2 dataset cleanup and clinic dataset support."""

from __future__ import annotations

import json
from pathlib import Path

from agent import v1_access, v1_engine
from agent.reading_contract import DECISION_LABELS, OUTCOME_BY_DECISION, SCHEMA_VERSION, classify_failure_reason
from agent.v1_policy import load_policy
from agent.v1_scope import apply_role_scope, disclosed_dimensions, exploratory_protected_columns

ROOT = Path(__file__).resolve().parents[1]

CLINIC_POLICY = {
    "policy_id": "clinic-v1",
    "dataset_id": "clinic",
    "as_of_utc": "2026-06-30T23:59:59Z",
    "subjects": {
        "item_noun": "clinic supply item",
        "id_column": "sku_id",
        "name_column": "sku_name",
        "id_pattern": r"SKU-\d{3}",
        "catalog": [
            {"id": "SKU-101", "name": "Nitrile Exam Gloves"},
            {"id": "SKU-102", "name": "Surgical Face Masks"},
        ],
    },
    "metrics": {
        "net_revenue": {"id": "net_revenue", "value_column": "net_revenue"},
        "on_time_rate": {"id": "on_time_rate", "value_column": "on_time_rate"},
    },
}


def test_reading_contract_2_1_0_and_shared_decision_labels():
    assert SCHEMA_VERSION == "2.1.0"
    assert set(DECISION_LABELS) == {"ANSWER", "EXPLORATORY", "ASK", "STOP", "DENIED"}
    assert OUTCOME_BY_DECISION["ANSWER"] == "official"
    assert OUTCOME_BY_DECISION["DENIED"] == "denied"
    assert classify_failure_reason("DENIED", "not allowed") == "restricted"
    assert classify_failure_reason("ASK", "timeout") == "system_error"


def test_clinic_structural_match_stops_when_reading_and_sql_disagree():
    result = {
        "decision": "ANSWER",
        "sql": 'SELECT "sku_id", SUM("net_revenue") FROM "clinic_shipments" WHERE "sku_id" = \'SKU-102\' GROUP BY "sku_id"',
    }
    reading = {"items_included": ["SKU-101"], "breakdown": "none"}
    checked = v1_engine._structural_match(result, reading, CLINIC_POLICY)
    assert checked["decision"] == "STOP"
    assert checked["reason"] == "coverage_mismatch"


def test_clinic_structural_match_allows_matching_sku():
    result = {
        "decision": "ANSWER",
        "sql": 'SELECT "sku_id", SUM("net_revenue") FROM "clinic_shipments" WHERE "sku_id" = \'SKU-101\' GROUP BY "sku_id"',
    }
    reading = {"items_included": ["SKU-101"], "breakdown": "none"}
    checked = v1_engine._structural_match(result, reading, CLINIC_POLICY)
    assert checked["decision"] == "ANSWER"


def test_clinic_access_policy_and_configurable_env(monkeypatch):
    v1_access._CACHE.clear()
    monkeypatch.setenv("ACCESS_DATASET", "clinic")
    pol = v1_access.load_access_policy()
    assert pol is not None
    assert sorted(pol.roles.keys()) == ["district_manager", "finance_lead", "viewer"]

    ok_sql = 'SELECT "sku_id", SUM("net_revenue") AS "net_revenue" FROM "clinic_shipments" WHERE "sku_id" = \'SKU-101\' GROUP BY "sku_id"'
    assert v1_access.check_executed(ok_sql, [{"sku_id": "SKU-101", "net_revenue": 100.0}], "finance_lead", True) == ""
    assert v1_access.check_executed(ok_sql, [{"sku_id": "SKU-101", "net_revenue": 100.0}], "viewer", True) != ""

    restricted_sql = 'SELECT "sku_id", SUM("supplier_cost") AS "supplier_cost" FROM "clinic_shipments" GROUP BY "sku_id"'
    assert v1_access.check_executed(restricted_sql, [{"sku_id": "SKU-101", "supplier_cost": 50.0}], "finance_lead", False) != ""

    metro_sql = 'SELECT "district", SUM("net_revenue") AS "net_revenue" FROM "clinic_shipments" WHERE "district" = \'Metro\' GROUP BY "district"'
    assert v1_access.check_executed(metro_sql, [{"district": "Metro", "net_revenue": 100.0}], "district_manager", False) == ""
    coastal_sql = 'SELECT "district", SUM("net_revenue") AS "net_revenue" FROM "clinic_shipments" WHERE "district" = \'Coastal\' GROUP BY "district"'
    assert v1_access.check_executed(coastal_sql, [{"district": "Coastal", "net_revenue": 100.0}], "district_manager", False) != ""


def test_clinic_strip_unallowed_returned_columns():
    rows = [{"sku_id": "SKU-101", "net_revenue": 100.0, "units_shipped": 50}]
    assert v1_access.strip_unallowed_returned_columns(rows, "viewer", dataset="clinic") == [{"sku_id": "SKU-101"}]
    assert v1_access.strip_unallowed_returned_columns(rows, "district_manager", dataset="clinic") == rows


def test_clinic_disclosed_dimensions_detects_clinic_dimensions():
    merged = v1_engine._overlay_shared_access(CLINIC_POLICY)
    sql = 'SELECT "clinic_tier", "district", SUM("net_revenue") AS "net_revenue" FROM "clinic_shipments" GROUP BY "clinic_tier", "district"'
    dims = disclosed_dimensions(sql, [{"clinic_tier": "Hospital", "district": "Metro"}], merged)
    assert "clinic_tier" in dims and "district" in dims


def test_catalog_dates_cache_is_keyed_by_dataset():
    v1_engine._CATALOG_DATES = {}

    class StubRuntime:
        def __init__(self):
            self.calls = []

        def execute_sql(self, sql, tables):
            self.calls.append((sql, list(tables)))
            return [{"promo_id": "PR-2501", "start_date": "2025-01-15"}]

    rt = StubRuntime()
    grocery_dates = v1_engine._catalog_dates(rt, load_policy())
    assert grocery_dates == {"PR-2501": "2025-01-15"}
    # Clinic declares no catalogDateColumn, so it returns empty without reusing grocery's cache.
    clinic_dates = v1_engine._catalog_dates(rt, CLINIC_POLICY)
    assert clinic_dates == {}
    assert len(rt.calls) == 1


def test_grocery_offline_sql_access_and_scope_unchanged():
    pol = v1_engine._overlay_shared_access(load_policy())
    # Dimension alias mapping from config: sku -> product
    assert v1_access.dimension_status("product", "sales_lift", dataset="grocery") == "exploratory"
    assert v1_access.dimension_status("region", "sales_lift", dataset="grocery") == "official"
    # Derived output permission from config: finance_partner may explore gross_margin_percent, merchandising_analyst may not
    assert "gross_margin_percent" not in exploratory_protected_columns(pol, "finance_partner")
    assert "gross_margin_percent" in exploratory_protected_columns(pol, "merchandising_analyst")
    # Scope qualification uses preferred_table ("stores") from config
    sql = (
        'SELECT "s"."store_id", SUM("d"."net_sales") AS "net_sales" '
        'FROM "daily_sales" "d" JOIN "stores" "s" ON "d"."store_id" = "s"."store_id" '
        'GROUP BY "s"."store_id" LIMIT 20'
    )
    scoped = apply_role_scope(sql, pol, "store_ops")
    assert '"s"."region" IN (\'Pacific\')' in scoped
    # Column stripping preserves sales_lift outputs for roles with daily_sales.net_sales, strips gross_margin for merchandising_analyst
    rows = [{"promo_id": "PR-2602", "sales_lift": 0.25, "promo_sales": 100.0, "gross_margin": 40.0, "gross_margin_percent": 0.4}]
    ma = v1_access.strip_unallowed_returned_columns(rows, "merchandising_analyst", dataset="grocery")
    assert ma == [{"promo_id": "PR-2602", "sales_lift": 0.25, "promo_sales": 100.0}]
    fp = v1_access.strip_unallowed_returned_columns(rows, "finance_partner", dataset="grocery")
    assert fp == rows
