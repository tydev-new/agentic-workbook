"""General defects: typed period, filters, metric merge, role change, ambiguity, mixed, retry, scope SQL."""

from __future__ import annotations

from agent.v1_engine import clear_session_store, handle_v1_request, _parse_filters
from agent.v1_policy import load_policy
from agent.v1_scope import apply_role_scope
from reading_block import reading_block, with_reading
from test_v1_coverage import CoverageStub, GROCERY, _ledger, _metric_retrieve, _row, _sql


def setup_function():
    clear_session_store()


def _stub(retrieve=None, rows=None):
    return CoverageStub(
        retrieve=retrieve or _metric_retrieve(_sql(GROCERY, "gross_margin_percent", "PR-2602"), "gross_margin_percent"),
        sql_rows=rows or [
            _row("PR-2601", "Spring Greens", margin_pct=0.4),
            _row("PR-2602", "Blueberry Bash", margin_pct=0.388889),
            _row("PR-2603", "Grape Glow", margin_pct=0.344445),
            _row("PR-2501", "Winter Citrus Push"),
        ],
        ledger_rows=[_ledger("PR-2601"), _ledger("PR-2602"), _ledger("PR-2603"), _ledger("PR-2501")],
    )


def _run(stub, prompt, role="merchandising_analyst", history=None, session="s", email="a@example.com"):
    return handle_v1_request(
        {"prompt": prompt, "role": role, "history": history or [], "session_id": session, "user_email": email},
        stub,
    )


def test_catalog_year_filter_is_not_an_unsupported_period():
    retrieve = _metric_retrieve(_sql(GROCERY, "gross_margin_percent", "PR-2602"), "gross_margin_percent", operation="rank")
    retrieve["answer"] = with_reading(
        "Rank.",
        reading_block(
            ["PR-2601", "PR-2602", "PR-2603"],
            ["gross_margin_percent"],
            operation="rank",
            period="other",
            filters="promotion run year = 2026",
            rank_order="high_to_low",
        ),
    )
    result = _run(_stub(retrieve), "rank the later catalog year")
    assert result["decision"] == "ANSWER", result.get("message")


def test_excluded_filter_value_is_typed():
    parsed = _parse_filters("region != Atlantic", load_policy())
    assert parsed is not None
    assert any(item[0] == "region" and item[1] == "Atlantic" and (len(item) == 2 or item[2] == "exclude") for item in parsed) or any(
        isinstance(item, tuple) and "exclude" in item for item in parsed
    )


def test_replace_one_metric_keeps_the_metric_that_was_kept():
    stub = _stub(_metric_retrieve(_sql(GROCERY, "sales_lift", "PR-2603"), "sales_lift", items=["PR-2603"]))
    first = _run(stub, "first metric", session="m")
    assert first["decision"] == "ANSWER"
    stub.retrieve_result = _metric_retrieve(_sql(GROCERY, "gross_margin", "PR-2603"), "gross_margin", items=["PR-2603"])
    stub.retrieve_result["answer"] = with_reading(
        "Both.",
        reading_block(
            ["PR-2603"],
            ["sales_lift", "gross_margin"],
            extra_lines=["items_followup: keep", "metrics_followup: add", "refers_to: latest"],
        ),
    )
    second = _run(stub, "add margin", history=[{"role": "user", "content": "first metric"}], session="m")
    assert second["decision"] == "ANSWER", second.get("message")
    stub.retrieve_result = _metric_retrieve(_sql(GROCERY, "gross_margin_percent", "PR-2603"), "gross_margin_percent", items=["PR-2603"])
    stub.retrieve_result["answer"] = with_reading(
        "Swap.",
        reading_block(
            ["PR-2603"],
            ["gross_margin_percent", "gross_margin"],
            extra_lines=["items_followup: keep", "metrics_followup: replace", "refers_to: latest"],
        ),
    )
    third = _run(stub, "replace lift keep margin", history=[{"role": "user", "content": "first metric"}, {"role": "user", "content": "add margin"}], session="m")
    assert third["decision"] == "ANSWER", third.get("message")
    metrics = (third.get("checked_reading") or {}).get("metrics") or []
    assert "gross_margin_percent" in metrics
    assert "gross_margin" in metrics
    assert "sales_lift" not in metrics


def test_role_change_keeps_session_record_and_rechecks_access():
    stub = _stub(_metric_retrieve(_sql(GROCERY, "gross_margin", "PR-2601"), "gross_margin", items=["PR-2601"]))
    stub.retrieve_result["answer"] = with_reading(
        "Region.",
        reading_block(["PR-2601"], ["gross_margin"], operation="breakdown", breakdown="region", extra_lines=["request_kind: exploratory"]),
    )
    first = _run(stub, "margin by region", role="finance_partner", session="role")
    assert first["decision"] == "EXPLORATORY", first.get("message")
    stub.retrieve_result["answer"] = with_reading(
        "Same.",
        reading_block(
            ["PR-2601"],
            ["gross_margin"],
            operation="breakdown",
            breakdown="region",
            extra_lines=["request_kind: exploratory", "items_followup: keep", "metrics_followup: keep", "breakdown_followup: keep", "refers_to: latest"],
        ),
    )
    second = _run(
        stub,
        "same regional view",
        role="merchandising_analyst",
        history=[{"role": "user", "content": "margin by region"}],
        session="role",
    )
    assert "lost the earlier context" not in (second.get("message") or "")
    assert second["decision"] == "DENIED", (second.get("decision"), second.get("message"))


def test_uncertain_item_choice_asks():
    retrieve = _metric_retrieve(_sql(GROCERY, "gross_margin_percent", "PR-2602"), "gross_margin_percent")
    retrieve["answer"] = with_reading(
        "Two.",
        reading_block(
            ["PR-2502", "PR-2601"],
            ["gross_margin_percent"],
            operation="compare",
            extra_lines=["item_identification: PR-2502=unclear, PR-2601=unclear", "candidates: PR-2502, PR-2601", "ambiguous: item choice is uncertain"],
        ),
    )
    result = _run(_stub(retrieve), "uncertain item")
    assert result["decision"] == "ASK", result.get("message")


def test_breakdown_only_is_not_mixed():
    retrieve = _metric_retrieve(_sql(GROCERY, "gross_margin", "PR-2602"), "gross_margin", items=["PR-2602"])
    retrieve["answer"] = with_reading(
        "Region.",
        reading_block(
            ["PR-2602"],
            ["gross_margin"],
            operation="breakdown",
            breakdown="region",
            extra_lines=["request_kind: mixed"],
        ),
    )
    result = _run(_stub(retrieve), "margin by region", role="finance_partner")
    assert result["decision"] == "EXPLORATORY", (result.get("decision"), result.get("message"))
    assert "Official part" not in (result.get("message") or "")


def test_invalid_restricted_choice_retries_once():
    class RetryStub(CoverageStub):
        def __init__(self):
            super().__init__(sql_rows=[_row("PR-2505", "Apple Harvest Week")], ledger_rows=[_ledger("PR-2505")])
            self.answers = [
                with_reading("No.", reading_block(["PR-2505"], "none", extra_lines=["restricted: contact data", "request_kind: other"])),
                with_reading("No.", reading_block(["PR-2505"], "none", extra_lines=["restricted: denied", "request_kind: other"])),
            ]

        def retrieve(self, messages):
            self.retrieve_calls += 1
            answer = self.answers[min(self.retrieve_calls - 1, len(self.answers) - 1)]
            return {"answer": answer, "retrievedContext": [], "citations": []}

    stub = RetryStub()
    result = _run(stub, "contact data", role="finance_partner")
    assert stub.retrieve_calls == 2
    assert result["decision"] == "DENIED", (result.get("decision"), result.get("message"))


def test_missing_reading_retries_once():
    class RetryStub(CoverageStub):
        def __init__(self):
            super().__init__(
                sql_rows=[_row("PR-2602", "Blueberry Bash")],
                ledger_rows=[_ledger("PR-2602")],
            )
            self.answers = [
                "No reading here.",
                with_reading("Lift.", reading_block(["PR-2602"], ["sales_lift"])),
            ]

        def retrieve(self, messages):
            self.retrieve_calls += 1
            answer = self.answers[min(self.retrieve_calls - 1, len(self.answers) - 1)]
            return {
                "answer": answer,
                "retrievedContext": [{"nodeId": "query:1", "properties": {"sourceQuery": {"stringValue": _sql(GROCERY, "sales_lift", "PR-2602")}}}],
                "citations": [],
            }

    stub = RetryStub()
    result = _run(stub, "sales lift")
    assert stub.retrieve_calls == 2
    assert result["decision"] == "ANSWER", (result.get("decision"), result.get("message"))


def test_scope_predicate_is_qualified_and_before_limit():
    sql = (
        'SELECT "s"."store_id", SUM("d"."units") AS "units" '
        'FROM "promotions" "p" JOIN "daily_sales" "d" ON "d"."sku_id" = "p"."sku_id" '
        'JOIN "stores" "s" ON "d"."store_id" = "s"."store_id" '
        'WHERE "p"."promo_id" = \'PR-2503\' GROUP BY "s"."store_id" LIMIT 20'
    )
    scoped = apply_role_scope(sql, load_policy(), "store_ops")
    assert "\"region\" IN" not in scoped.replace('"s"."region"', "")
    assert '"s"."region"' in scoped or ".\"region\"" in scoped
    assert scoped.lower().index("region") < scoped.lower().index("limit")
    assert "limit 20 and" not in scoped.lower()


def test_instruction_restricted_choice_is_denied():
    retrieve = with_reading("No.", reading_block(["PR-2505"], "none", extra_lines=["restricted: denied for contact data", "request_kind: other"]))
    stub = CoverageStub(retrieve={"answer": retrieve, "retrievedContext": [], "citations": []}, sql_rows=[_row("PR-2505", "Apple Harvest Week")], ledger_rows=[_ledger("PR-2505")])
    result = _run(stub, "contact data", role="finance_partner")
    assert result["decision"] == "DENIED", (result.get("decision"), result.get("message"))


def _scope_sql(table_form, alias_stores=True):
    stores = table_form("stores")
    promotions = table_form("promotions")
    sales = table_form("daily_sales")
    store_ref = '"s"' if alias_stores else stores
    return (
        f'SELECT {store_ref}."store_id", {store_ref}."store_name", ROUND(SUM("d"."net_sales"), 2) AS "net_sales" '
        f'FROM {promotions} AS "p" JOIN {sales} AS "d" ON "d"."sku_id" = "p"."sku_id" '
        f'JOIN {stores}' + (' AS "s"' if alias_stores else '') + f' ON "d"."store_id" = {store_ref}."store_id" '
        f'WHERE "p"."promo_id" = \'PR-2603\' GROUP BY {store_ref}."store_id", {store_ref}."store_name" ORDER BY {store_ref}."store_id" LIMIT 20'
    )


def test_scope_rewrite_qualifies_plain_quoted_and_glue_tables():
    forms = {
        "plain": lambda name: name,
        "quoted": lambda name: f'"{name}"',
        "glue": lambda name: f'"arn:aws:glue:us-east-1:<ACCOUNT_ID>:table/aw_eval_v2_dev/{name}"',
    }
    for label, form in forms.items():
        for aliased in (True, False):
            sql = _scope_sql(form, alias_stores=aliased)
            scoped = apply_role_scope(sql, load_policy(), "store_ops")
            assert '"region"' not in scoped.replace('"s"."region"', '').replace('"stores"."region"', ''), (label, aliased, scoped)
            assert ".\"region\"" in scoped, (label, aliased, scoped)
            assert scoped.lower().index("region") < scoped.lower().rindex("limit"), (label, aliased, scoped)
            assert "limit 20 and" not in scoped.lower()
