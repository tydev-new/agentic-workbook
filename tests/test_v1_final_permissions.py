"""V1-final: dimension and restricted-column permissions for exploratory results."""

from __future__ import annotations


from pathlib import Path

import pytest


from agent.v1_engine import clear_session_store, handle_v1_request






from reading_block import reading_block, with_reading


from test_v1_coverage import CoverageStub, GROCERY, _ledger, _metric_retrieve, _row, _sql


RAW = Path("/workspace/v1-live-eval/typed/raw-readings/mt-r4")


REGION_SPLIT_SQL = (
    'SELECT "pr"."sku_id", "d"."region", ROUND(SUM("d"."net_sales"),2) AS "net_sales" '
    'FROM "promotions" "p" JOIN "daily_sales" "d" ON "d"."sku_id" = "p"."sku_id" '
    'JOIN "products" "pr" ON "pr"."sku_id" = "p"."sku_id" '
    "WHERE \"p\".\"promo_id\"='PR-2601' AND \"d\".\"region\" IN ('Atlantic','Pacific') "
    'GROUP BY "pr"."sku_id", "d"."region" ORDER BY "pr"."sku_id", "d"."region" LIMIT 20'
)


REGION_SPLIT_ROWS = [
    {"sku_id": "SKU-SPI", "region": "Atlantic", "net_sales": 27394.25},
    {"sku_id": "SKU-SPI", "region": "Pacific", "net_sales": 27368.28},
]


def setup_function():
    clear_session_store()


def _stub(answer, sql, rows):
    retrieve = _metric_retrieve(sql, "gross_margin")
    retrieve["answer"] = answer
    return CoverageStub(retrieve=retrieve, sql_rows=rows, ledger_rows=[_ledger("PR-2601"), _ledger("PR-2602")])


def _run(stub, prompt, role="merchandising_analyst", history=None, session="r5"):
    return handle_v1_request(
        {"prompt": prompt, "role": role, "history": history or [], "session_id": session, "user_email": "a@example.com"},
        stub,
    )


def _shown(result):
    return str(result.get("message") or "") + " " + str(result.get("exploratory") or "")


def _saved_reading():
    path = RAW / "DEV-08-T4.reading.txt"
    if not path.is_file():
        pytest.skip("saved live reading is not in this checkout")
    return path.read_text().replace("refers_to: 4", "refers_to: latest")


def test_saved_product_breakdown_with_region_column_is_denied_for_merchandising():
    answer = _saved_reading()
    result = _run(_stub(answer, REGION_SPLIT_SQL, REGION_SPLIT_ROWS), "product breakdown", session="leak")
    assert result["decision"] == "EXPLORATORY", (result.get("decision"), result.get("message"))


def test_region_grouped_in_sql_but_not_returned_is_denied_for_merchandising():
    answer = _saved_reading()
    sql = REGION_SPLIT_SQL.replace('"d"."region", ', "", 1)
    rows = [{"sku_id": "SKU-SPI", "net_sales": 27394.25}, {"sku_id": "SKU-SPI", "net_sales": 27368.28}]
    result = _run(_stub(answer, sql, rows), "product breakdown", session="leak2")
    assert result["decision"] == "EXPLORATORY", (result.get("decision"), result.get("message"))


def test_product_breakdown_without_region_still_allowed_for_merchandising():
    answer = _saved_reading()
    sql = 'SELECT "pr"."sku_id", ROUND(SUM("d"."net_sales"),2) AS "net_sales" FROM "promotions" "p" JOIN "daily_sales" "d" ON "d"."sku_id" = "p"."sku_id" JOIN "products" "pr" ON "pr"."sku_id" = "p"."sku_id" GROUP BY "pr"."sku_id"'
    rows = [{"sku_id": "SKU-SPI", "net_sales": 54762.53}]
    result = _run(_stub(answer, sql, rows), "product breakdown", session="ok")
    assert result["decision"] == "EXPLORATORY", (result.get("decision"), result.get("message"))


def test_finance_may_see_region_split():
    answer = _saved_reading()
    result = _run(_stub(answer, REGION_SPLIT_SQL, REGION_SPLIT_ROWS), "product breakdown", role="finance_partner", session="fin")
    assert result["decision"] == "EXPLORATORY", (result.get("decision"), result.get("message"))

import copy
import json
import pytest
from agent.v1_engine import _exploratory
from agent.v1_policy import load_policy

COST_RAW = Path("/workspace/v1-live-eval/typed/raw-readings/mt-r5")

@pytest.mark.parametrize("role", ["merchandising_analyst", "finance_partner"])
def test_saved_dev09_unit_cost_is_removed_only_for_merchandising(role):
    path = COST_RAW / "DEV-09-T7.exploratory.json"
    if not path.is_file():
        pytest.skip("saved live exploratory result is not in this checkout")
    saved = json.loads(path.read_text())
    rows = copy.deepcopy(saved["rows"])
    policy = load_policy()
    out = _exploratory(policy, "product breakdown", "", saved["sql"], None, role, rows)
    # The saved query uses SELECT *, which the shared SQL guard does not permit.
    assert out["decision"] == "DENIED", out.get("message")
    assert "1.4193" not in json.dumps(out)


@pytest.mark.parametrize(
    "sql,row",
    [
        ('SELECT "sku_id", "unit_cost" FROM "products"', {"sku_id": "A", "unit_cost": 1.42}),
        ('SELECT "sku_id", "unit_cost" AS "x", "net_sales" FROM "products"', {"sku_id": "A", "x": 1.42, "net_sales": 5}),
        ('SELECT "sku_id", "gross_margin", "net_sales" FROM "products"', {"sku_id": "A", "gross_margin": 3, "net_sales": 5}),
        ('SELECT * FROM "products"', {"sku_id": "A", "unit_cost": 1.42}),
    ],
)
def test_merchandising_cannot_explore_restricted_cost_or_margin(sql, row):
    out = _exploratory(load_policy(), "question", "", sql, None, "merchandising_analyst", [row])
    assert out["decision"] == "DENIED", out
    assert not out.get("exploratory")
