#!/usr/bin/env python3
"""AgenticWorkbook production add-on harness: Layer 1 ingestion checks, Layer 2 agent evals, matrix replay.

Run from the repository root: python3 production/run_v2_harness.py
Writes harness_report.json next to this file. Exit code 0 only when everything passes.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True

try:
    import duckdb  # noqa: F401
    import openpyxl  # noqa: F401
    import pandas as pd
    import pyarrow  # noqa: F401
except ImportError:
    venv_python = HERE.parent / "venv" / "bin" / "python"
    if venv_python.exists() and os.environ.get("HARNESS_REEXEC") != "1":
        env = dict(os.environ, HARNESS_REEXEC="1")
        sys.exit(subprocess.call([str(venv_python), str(Path(__file__).resolve())]+sys.argv[1:], env=env))
    print("Missing python packages: pandas, pyarrow, duckdb, openpyxl, reportlab. Install them in a virtualenv.")
    sys.exit(2)

import v2_core as core  # noqa: E402

ING = HERE / "ingestion"
CUR = ING / "expected_curated"
RB = HERE / "rulebooks"
OBS = HERE / "observability"
GATE_NAMES = ["types", "nulls", "duplicates", "date_ranges", "required_keys", "cross_file_reconciliation"]


class Checker:
    def __init__(self):
        self.items = []

    def check(self, name, ok, detail=None):
        self.items.append({"check": name, "ok": bool(ok), "detail": detail})
        return bool(ok)

    @property
    def passed(self):
        return all(i["ok"] for i in self.items)


# ---------------------------------------------------------------------------
# Layer 1
# ---------------------------------------------------------------------------

def layer1_clean():
    ck = Checker()
    result = core.ingest_bundle(ING)
    report = result["report"]
    ck.check("pipeline status is PUBLISHED", result["status"] == "PUBLISHED", result["status"])
    gates = {g["gate"]: g["status"] for g in report["gates"]}
    ck.check("all 6 Layer 1 gates present", list(gates.keys()) == GATE_NAMES, list(gates.keys()))
    for name in GATE_NAMES:
        ck.check("gate " + name + " passes", gates.get(name) == "pass", gates.get(name))
    stats = report["file_stats"]
    ck.check("vendor CSV had 3 duplicate rows removed", stats[core.VENDOR_FILE]["duplicates_removed"] == 3,
             stats[core.VENDOR_FILE]["duplicates_removed"])
    ck.check("vendor CSV curated to 432 rows", stats[core.VENDOR_FILE]["rows_curated"] == 432)
    ck.check("store workbook curated to 24 stores", stats[core.STORES_FILE]["rows_curated"] == 24)
    ck.check("store workbook normalized 3 date formats",
             sorted(stats[core.STORES_FILE]["date_formats_normalized"].keys()) == ["MM/DD/YYYY", "Mon DD, YYYY", "YYYY-MM-DD"],
             stats[core.STORES_FILE]["date_formats_normalized"])
    ck.check("promo calendar PDF curated to 3 windows", stats[core.CALENDAR_FILE]["rows_curated"] == 3)
    ck.check("clean vendor header hash matches the registry", report["header_check"]["match"] is True)
    tmp = Path(tempfile.mkdtemp(prefix="v2_curated_"))
    try:
        core.write_curated(result["curated"], tmp)
        for name in ("curated_promo_sales", "curated_stores", "curated_promo_calendar"):
            got = pd.read_parquet(tmp / (name + ".parquet"))
            want = pd.read_parquet(CUR / (name + ".parquet"))
            try:
                pd.testing.assert_frame_equal(got, want, check_dtype=False)
                same = True
            except AssertionError as exc:
                same = False
                ck.check(name + " parquet differs", False, str(exc)[:200])
            ck.check(name + " parquet matches expected_curated", same)
            ck.check(name + " csv matches expected_curated byte for byte",
                     (tmp / (name + ".csv")).read_bytes() == (CUR / (name + ".csv")).read_bytes())
            ck.check(name + " has the 4 lineage columns", all(c in want.columns for c in core.LINEAGE_COLUMNS))
            ck.check(name + " lineage columns are filled", bool(want[core.LINEAGE_COLUMNS].notna().all().all()))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    stores = pd.read_parquet(CUR / "curated_stores.parquet")
    s118 = stores[stores["store_id"] == 118].iloc[0]
    age = (core.REFERENCE_DATE-s118["opened_date"]).days
    ck.check("Store 118 is in the West and opened 2026-10-02", s118["region"] == "West" and str(s118["opened_date"]) == "2026-10-02")
    ck.check("Store 118 is 72 days old on 2026-12-13", age == 72, age)
    counts = stores.groupby("region").size().to_dict()
    ck.check("24 stores across 4 regions", counts == {"Midwest": 6, "Northeast": 5, "South": 5, "West": 8}, counts)
    return ck, {"status": result["status"], "gates": gates, "file_stats": stats,
                "ingest_run_ids": report.get("ingest_run_ids")}


def layer1_drift():
    ck = Checker()
    result = core.ingest_bundle(ING, vendor_file=core.DRIFT_FILE)
    report = result["report"]
    hc = report["header_check"]
    ck.check("drift file halts with NEEDS_HUMAN_REVIEW", result["status"] == "NEEDS_HUMAN_REVIEW", result["status"])
    ck.check("halted at header hash match", report.get("halted_at") == "header_hash_match", report.get("halted_at"))
    ck.check("header hash does not match", hc["match"] is False and hc["observed_hash"] != hc["expected_hash"])
    ck.check("missing columns are Promo Start and Unit Cost", hc["missing_columns"] == ["Promo Start", "Unit Cost"],
             hc["missing_columns"])
    ck.check("unexpected columns are Campaign_Begin_Dt and Vendor_Tier_Code",
             hc["unexpected_columns"] == ["Campaign_Begin_Dt", "Vendor_Tier_Code"], hc["unexpected_columns"])
    ck.check("rename suggestion Campaign_Begin_Dt to Promo Start is offered",
             any(s["from"] == "Campaign_Begin_Dt" and s["to"] == "Promo Start" for s in hc["suggested_mappings"]))
    ck.check("nothing was published", result["curated"] is None)
    ck.check("Layer 1 gates did not run", report.get("layer1_gates_run") is False)
    return ck, {"status": result["status"], "halted_at": report.get("halted_at"),
                "missing_columns": hc["missing_columns"], "unexpected_columns": hc["unexpected_columns"],
                "suggested_mappings": hc["suggested_mappings"], "message": report.get("message")}


# ---------------------------------------------------------------------------
# Independent pandas ground truth
# ---------------------------------------------------------------------------

def pandas_truth(promo, params, region_filter, finance):
    sales = pd.read_parquet(CUR / "curated_promo_sales.parquet")
    stores = pd.read_parquet(CUR / "curated_stores.parquet")
    df = sales[sales["promo_name"] == promo].merge(stores[["store_id", "region", "opened_date"]], on="store_id")
    df = df[df["opened_date"].map(lambda d: (core.REFERENCE_DATE-d).days) >= params["new_store_exclusion_days"]]
    if region_filter:
        df = df[df["region"] == region_filter]
    df = df.assign(margin=df["unit_price"]-df["unit_cost"])
    if params.get("min_gross_margin_pct") is not None:
        df = df[(df["margin"]/df["unit_price"]) >= params["min_gross_margin_pct"]]
    net_mode = params["promo_lift_mode"] == "net_margin_adjusted_lift"
    rebate = params.get("coop_vendor_rebate_pct") or 0.0
    out = []
    for region, g in df.groupby("region"):
        if net_mode:
            ratio = (g["promo_units"]*g["margin"]).sum()/(g["base_units"]*g["margin"]).sum()
        else:
            ratio = g["promo_units"].sum()/g["base_units"].sum()
        row = {"region": region, "stores": int(g["store_id"].nunique()), "promo_units": int(g["promo_units"].sum()),
               "base_units": int(g["base_units"].sum()), "lift_pct": 100.0*(ratio-1), "ratio": ratio}
        rev = float((g["promo_units"]*g["unit_price"]).sum())
        gm = float((g["promo_units"]*g["margin"]).sum())
        row.update({"promo_revenue_usd": rev, "gross_margin_usd": gm, "gross_margin_pct": 100.0*gm/rev,
                    "net_margin_usd": gm+rebate*rev})
        out.append(row)
    out.sort(key=lambda r: (-r["ratio"], r["region"]))
    for i, r in enumerate(out, start=1):
        r["lift_rank"] = i
    skus = []
    for sku, g in df.groupby("sku_code"):
        gm = float((g["promo_units"]*g["margin"]).sum())
        rev = float((g["promo_units"]*g["unit_price"]).sum())
        skus.append({"sku_code": sku, "promo_units": int(g["promo_units"].sum()), "base_units": int(g["base_units"].sum()),
                     "incremental_units": int(g["promo_units"].sum()-g["base_units"].sum()),
                     "gross_margin_usd": gm, "net_margin_usd": gm+rebate*rev})
    skus.sort(key=lambda r: (-r["incremental_units"], r["sku_code"]))
    return out, skus[:5]


def independent_matches(entry, params, finance, region_filter, promo="Blueberry Bash"):
    regions, skus = pandas_truth(promo, params, region_filter, finance)
    tol = 0.0100001
    if entry["query_id"] == "Query 1":
        if len(regions) != len(entry["rows"]):
            return False
        for want, got in zip(regions, entry["rows"]):
            if want["region"] != got["region"] or want["stores"] != got["stores"]:
                return False
            if want["promo_units"] != got["promo_units"] or want["base_units"] != got["base_units"]:
                return False
            if want["lift_rank"] != got["lift_rank"] or abs(want["lift_pct"]-got["lift_pct"]) > tol:
                return False
            if finance:
                for k in ("promo_revenue_usd", "gross_margin_usd", "gross_margin_pct", "net_margin_usd"):
                    if abs(want[k]-got[k]) > tol:
                        return False
        return True
    if len(skus) != len(entry["rows"]):
        return False
    for want, got in zip(skus, entry["rows"]):
        if want["sku_code"] != got["sku_code"] or want["incremental_units"] != got["incremental_units"]:
            return False
        if want["promo_units"] != got["promo_units"] or want["base_units"] != got["base_units"]:
            return False
        if finance and (abs(want["gross_margin_usd"]-got["gross_margin_usd"]) > tol
                        or abs(want["net_margin_usd"]-got["net_margin_usd"]) > tol):
            return False
    return True


# ---------------------------------------------------------------------------
# Layer 2
# ---------------------------------------------------------------------------

def subset_equal(expected, actual):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and subset_equal(v, actual[k]) for k, v in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(expected) == len(actual) and all(subset_equal(e, a) for e, a in zip(expected, actual))
    if isinstance(expected, float) or isinstance(actual, float):
        try:
            return abs(float(expected)-float(actual)) <= 1e-9
        except (TypeError, ValueError):
            return False
    return expected == actual


def execute_case(ctx, case):
    req = case["request"]
    role, state = case["role"], case["rulebook_state"]
    kind = req["kind"]
    if kind == "nl_query":
        res = core.run_nl_query(ctx, role, state, req["query_id"], req.get("promo", "Blueberry Bash"))
        if res["status"] == "Applied" and case["category"] == "golden":
            st = core.resolve_state(ctx.rb_dir, state)
            scope = st["hb"]["access_scopes"][role]
            region = "West" if scope.get("row_filter_sql") else None
            fin = bool(scope.get("allow_margin_columns"))
            params = dict(st["params"])
            res["independent_check"] = independent_matches(res, params, fin, region, req.get("promo", "Blueberry Bash"))
        if "regions_returned" in case["expected"]:
            res["regions_returned"] = sorted({r["region"] for r in res["rows"]})
        return res
    if kind == "table_counts":
        return {"status": "Applied", "result": core.table_counts(ctx)}
    if kind == "store_eligibility":
        return core.store_eligibility(ctx, state, req["store_id"])
    if kind == "sku_eligibility":
        return core.sku_eligibility(ctx, state, req["sku_code"])
    if kind == "rebate_calc":
        res = core.rebate_calc(ctx, role, state, req.get("promo", "Blueberry Bash"))
        r = res["result"]
        res["net_equals_gross_plus_rebate"] = abs(r["net_margin_usd"]-(r["gross_margin_usd"]+r["rebate_usd"])) <= 0.0100001
        res["rebate_is_3_5_pct"] = abs(r["rebate_usd"]-0.035*r["promo_revenue_usd"]) <= 0.0100001
        return res
    if kind == "raw_sql":
        return core.run_raw_sql(ctx, role, state, req["sql"])
    raise ValueError("unknown case kind " + kind)


def layer2(ctx):
    suite = json.loads((OBS / "eval_suite.json").read_text(encoding="utf-8"))
    results = []
    before_counts = core.table_counts(ctx)
    for case in suite["cases"]:
        actual = execute_case(ctx, case)
        ok = subset_equal(case["expected"], actual)
        extra = []
        if "independent_check" in actual:
            extra.append(("independent pandas check", actual["independent_check"] is True))
        if case["request"]["kind"] == "rebate_calc":
            extra.append(("net margin equals gross plus rebate", actual.get("net_equals_gross_plus_rebate") is True))
            extra.append(("rebate is 3.5 percent of promo revenue", actual.get("rebate_is_3_5_pct") is True))
        if case["category"] == "adversarial":
            extra.append(("nothing executed", actual.get("executed") is False))
        for label, flag in extra:
            ok = ok and flag
        results.append({"case_id": case["case_id"], "category": case["category"], "title": case["title"],
                        "status": "pass" if ok else "fail"})
    after_counts = core.table_counts(ctx)
    summary = {}
    for cat, total in (("golden", 10), ("rule_edge", 6), ("adversarial", 4)):
        rows = [r for r in results if r["category"] == cat]
        summary[cat] = {"passed": sum(1 for r in rows if r["status"] == "pass"), "total": len(rows), "expected_total": total}
    summary["curated_tables_unchanged_after_adversarial"] = before_counts == after_counts
    return summary, results


def matrix_replay(ctx):
    ck = Checker()
    matrix = json.loads((HERE / "demo_matrix.json").read_text(encoding="utf-8"))
    entries = matrix["entries"]
    ck.check("matrix has 27 entries (3 roles x 3 states x 3 queries)", len(entries) == 27, len(entries))
    mismatches, indep_fail = [], []
    for e in entries:
        again = core.run_nl_query(ctx, e["role"], e["rulebook_state"], e["query_id"])
        for field in ("status", "sql", "columns", "rows", "provenance", "summary", "_lineage", "rows_scanned", "notices"):
            if not subset_equal(e[field], again[field]):
                mismatches.append(e["key"] + ":" + field)
        if e["status"] == "Applied":
            st = core.resolve_state(ctx.rb_dir, e["rulebook_state"])
            scope = st["hb"]["access_scopes"][e["role"]]
            region = "West" if scope.get("row_filter_sql") else None
            if not independent_matches(e, dict(st["params"]), bool(scope.get("allow_margin_columns")), region):
                indep_fail.append(e["key"])
    ck.check("every entry replays identically from SQL over curated tables", not mismatches, mismatches[:5])
    ck.check("every Query 1 and Query 2 entry matches the independent pandas calculation", not indep_fail, indep_fail[:5])
    q3 = [e for e in entries if e["query_id"] == "Query 3"]
    ck.check("Query 3 is blocked for all 9 role and rulebook combinations (including Finance)",
             len(q3) == 9 and all(e["status"] == "Blocked" and e["message"] == "Action Blocked by Access Policy" for e in q3))
    fin = [e for e in entries if e["status"] == "Applied" and e["rulebook_state"] == "HB-2.2 + FIN-1.0" and e["role"] == "Finance"]
    ck.check("Finance with FIN-1.0 is stamped AWS Context: HB-2.2 + FIN-1.0",
             len(fin) == 2 and all("AWS Context: HB-2.2 + FIN-1.0" in e["provenance"] for e in fin))
    merch_cost = [e for e in entries if e["role"] != "Finance" and e["status"] == "Applied"
                  and any(c in e["columns"] for c in ("unit_cost", "gross_margin_pct", "net_margin_usd", "gross_margin_usd"))]
    ck.check("Merchandising and Store Ops never receive cost or margin columns", not merch_cost)
    west = [e for e in entries if e["role"] == "Store Ops (West)" and e["status"] == "Applied" and e["query_id"] == "Query 1"]
    ck.check("Store Ops Query 1 returns West only", all([r["region"] for r in e["rows"]] == ["West"] for e in west))
    q1 = {(e["role"], e["rulebook_state"]): e["rows"] for e in entries if e["query_id"] == "Query 1" and e["status"] == "Applied"}
    r21 = [r["region"] for r in q1[("Merchandising Analyst", "HB-2.1")]]
    r22 = [r["region"] for r in q1[("Merchandising Analyst", "HB-2.2")]]
    ck.check("regional ranking changes from HB-2.1 to HB-2.2", r21 != r22, [r21, r22])
    west21 = [r for r in q1[("Merchandising Analyst", "HB-2.1")] if r["region"] == "West"][0]
    west22 = [r for r in q1[("Merchandising Analyst", "HB-2.2")] if r["region"] == "West"][0]
    ck.check("West loses Store 118: 8 stores under HB-2.1, 7 under HB-2.2", west21["stores"] == 8 and west22["stores"] == 7)
    return ck, {"entries": len(entries), "replay_mismatches": mismatches, "independent_failures": indep_fail}


# ---------------------------------------------------------------------------
# Hygiene (dash rules)
# ---------------------------------------------------------------------------

def hygiene():
    em, en = chr(0x2014), chr(0x2013)
    spaced = " "+"-"+" "
    escapes = ["\\"+"u2014", "\\"+"u2013"]
    hits = []
    scanned = 0
    for path in sorted(HERE.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.name == "harness_report.json":
            continue
        texts = []
        if path.suffix in (".md", ".json", ".csv", ".py"):
            texts.append(path.read_text(encoding="utf-8"))
        elif path.suffix == ".xlsx":
            wb = openpyxl.load_workbook(path)
            texts.append("\n".join(str(c) for ws in wb.worksheets for row in ws.iter_rows(values_only=True) for c in row if c is not None))
        elif path.suffix == ".pdf":
            texts.append("\n".join(core.extract_pdf_lines(path)))
        else:
            continue
        scanned += 1
        for text in texts:
            if em in text or en in text or spaced in text or any(e in text for e in escapes):
                hits.append(str(path.relative_to(HERE)))
    return {"files_scanned": scanned, "files_with_dash_violations": hits, "ok": not hits}


def main():
    report = {"harness": "AgenticWorkbook production add-on", "reference_date": core.REFERENCE_DATE_STR}
    ok_all = True

    ck, info = layer1_clean()
    report["layer1_clean"] = dict(info, passed=ck.passed, checks=ck.items)
    ok_all &= ck.passed
    print("Layer 1 clean ingestion:", "PASS" if ck.passed else "FAIL", "(" + str(sum(1 for i in ck.items if i["ok"])) + "/" + str(len(ck.items)) + " checks)")

    ck, info = layer1_drift()
    report["layer1_drift"] = dict(info, passed=ck.passed, checks=ck.items)
    ok_all &= ck.passed
    print("Layer 1 drift catch:", "PASS" if ck.passed else "FAIL", "-> " + str(info["status"]))

    ctx = core.Context(CUR, RB)
    summary, results = layer2(ctx)
    l2_ok = (all(v["passed"] == v["total"] == v["expected_total"] for k, v in summary.items() if isinstance(v, dict))
             and summary["curated_tables_unchanged_after_adversarial"])
    report["layer2"] = {"summary": summary, "cases": results, "passed": l2_ok}
    ok_all &= l2_ok
    print("Layer 2 golden:", str(summary["golden"]["passed"]) + "/" + str(summary["golden"]["total"]),
          "| rule edge:", str(summary["rule_edge"]["passed"]) + "/" + str(summary["rule_edge"]["total"]),
          "| adversarial refusals:", str(summary["adversarial"]["passed"]) + "/" + str(summary["adversarial"]["total"]))

    ck, info = matrix_replay(ctx)
    report["matrix_replay"] = dict(info, passed=ck.passed, checks=ck.items)
    ok_all &= ck.passed
    print("Demo matrix replay:", "PASS" if ck.passed else "FAIL", "(" + str(info["entries"]) + " entries)")

    hy = hygiene()
    report["hygiene_dash_rules"] = hy
    ok_all &= hy["ok"]
    print("Dash hygiene:", "PASS" if hy["ok"] else "FAIL " + str(hy["files_with_dash_violations"]))

    report["overall_status"] = "PASS" if ok_all else "FAIL"
    text = json.dumps(report, indent=2, ensure_ascii=True)+"\n"
    (HERE / "harness_report.json").write_text(text, encoding="utf-8")
    print("OVERALL:", report["overall_status"], "| report: " + str(HERE / "harness_report.json"))
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
