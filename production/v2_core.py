#!/usr/bin/env python3
"""Core engine for the AgenticWorkbook production add-on.

Contains three parts used by the generator and the harness:
  1. The deterministic ingestion pipeline (Layer 1 gates, lineage, curated tables).
  2. The role policy engine (read only, row and column scoping, PII refusal).
  3. The SQL query engine that answers Query 1, Query 2 and Query 3 over curated tables.

All data is synthetic. Nothing here talks to any network or cloud service.

Rulebook JSON is checked on load. Values that are concatenated into SQL (exclusion
days, percents, lift mode, row filters) have to be real numbers or known names.
A tampered file is refused before any SQL is built.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import re
import shutil
import subprocess
from datetime import date, datetime
from pathlib import Path

import duckdb
import pandas as pd

REFERENCE_DATE = date(2026, 12, 13)
REFERENCE_DATE_STR = "2026-12-13"
INGESTED_AT = "2026-12-13T15:00:00Z"
EXECUTED_AT = "2026-12-13T16:00:00Z"
AUTO_APPROVER = "system:layer1_auto_pass"
LINEAGE_COLUMNS = ["source_file", "ingest_run_id", "approved_by", "ingested_at"]

VENDOR_FILE = "vendor_promos_q4.csv"
DRIFT_FILE = "vendor_promos_q4_drift.csv"
STORES_FILE = "store_openings.xlsx"
CALENDAR_FILE = "promo_calendar_q4.pdf"

SALES_HEADER_MAP = {
    "Promo Start": "promo_start",
    "Promo End": "promo_end",
    "SKU Code": "sku_code",
    "Store ID": "store_id",
    "Promo Units": "promo_units",
    "Base Units": "base_units",
    "Unit Price": "unit_price",
    "Unit Cost": "unit_cost",
    "Promo Name": "promo_name",
}

STORE_HEADER_SYNONYMS = {
    "storeid": "store_id",
    "storeno": "store_id",
    "storename": "store_name",
    "city": "city",
    "state": "state",
    "st": "state",
    "region": "region",
    "opened": "opened_date",
    "opendate": "opened_date",
    "sqft": "square_feet",
    "squarefeet": "square_feet",
}

HEADER_SYNONYM_GROUPS = [
    {"start", "begin", "from", "open"},
    {"end", "finish", "stop", "until", "close"},
    {"cost", "cogs"},
    {"units", "qty", "quantity"},
    {"price", "retail"},
]

REGIONS = ["West", "Midwest", "Northeast", "South"]
VALID_DATE_FORMATS = {"%Y-%m-%d": "YYYY-MM-DD", "%m/%d/%Y": "MM/DD/YYYY", "%b %d, %Y": "Mon DD, YYYY"}

PROMO_NAMES = ["Blueberry Bash", "Autumn Harvest", "Holiday Pantry"]

SKU_LABELS = {
    "BB-1001": "Fresh Blueberries 6 oz",
    "BB-1002": "Blueberry Muffins 4 ct",
    "BB-1003": "Blueberry Greek Yogurt",
    "BB-1004": "Blueberry Pancake Mix",
    "BB-1005": "Frozen Blueberries 16 oz",
    "BB-1006": "Blueberry Preserves",
    "BB-1007": "Blueberry Cereal Bars (clearance)",
    "BB-1008": "Blueberry Soda 12 pack (clearance)",
    "AH-2001": "Honeycrisp Apples 3 lb",
    "AH-2002": "Pumpkin Spice Granola",
    "AH-2003": "Butternut Squash Soup",
    "AH-2004": "Apple Cider Gallon",
    "AH-2005": "Cinnamon Oat Bread",
    "HP-3001": "Holiday Baking Flour 5 lb",
    "HP-3002": "Cranberry Sauce Can",
    "HP-3003": "Stuffing Mix",
    "HP-3004": "Chicken Stock Carton",
    "HP-3005": "Pecan Halves 8 oz",
}


# ---------------------------------------------------------------------------
# Part 1: deterministic ingestion pipeline
# ---------------------------------------------------------------------------

def header_hash(headers):
    normalized = sorted(h.strip().lower() for h in headers)
    return hashlib.sha256("|".join(normalized).encode("utf-8")).hexdigest()[:16]


def vendor_registry():
    expected = list(SALES_HEADER_MAP.keys())
    return {"source_type": "vendor_promos", "expected_headers": expected, "header_hash": header_hash(expected)}


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _run_id(digest):
    return "ing-" + REFERENCE_DATE.strftime("%Y%m%d") + "-" + digest[:10]


def parse_mixed_date(value):
    """Parse the three date formats seen in the store export. Returns (date, format_label)."""
    if isinstance(value, datetime):
        return value.date(), "excel_datetime"
    if isinstance(value, date):
        return value, "excel_date"
    text = str(value).strip()
    for fmt, label in VALID_DATE_FORMATS.items():
        try:
            return datetime.strptime(text, fmt).date(), label
        except ValueError:
            continue
    raise ValueError("unrecognized date: " + repr(text))


def _tokens(name):
    return {t for t in re.split(r"[^a-z0-9]+", name.lower()) if t}


def suggest_mappings(missing, unexpected):
    suggestions = []
    for new_col in unexpected:
        new_tokens = _tokens(new_col)
        for old_col in missing:
            old_tokens = _tokens(old_col)
            shared = False
            for group in HEADER_SYNONYM_GROUPS:
                if (new_tokens & group) and (old_tokens & group):
                    shared = True
            if shared:
                suggestions.append({"from": new_col, "to": old_col, "confidence": "medium",
                                    "reason": "synonym match on header words"})
    return suggestions


def check_vendor_headers(headers):
    registry = vendor_registry()
    observed = [h.strip() for h in headers]
    observed_hash = header_hash(observed)
    expected = registry["expected_headers"]
    result = {
        "gate": "header_hash_match",
        "expected_hash": registry["header_hash"],
        "observed_hash": observed_hash,
        "match": observed_hash == registry["header_hash"],
        "missing_columns": sorted(set(expected).difference(observed)),
        "unexpected_columns": sorted(set(observed).difference(expected)),
    }
    result["suggested_mappings"] = suggest_mappings(result["missing_columns"], result["unexpected_columns"])
    return result


def read_vendor_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.reader(fh)
        headers = next(reader)
        rows = [r for r in reader if any(c.strip() for c in r)]
    return headers, rows


def _to_int(text):
    cleaned = text.strip().replace(",", "")
    if not re.fullmatch(r"\d+", cleaned):
        raise ValueError("not an integer: " + repr(text))
    return int(cleaned)


def _to_float(text):
    cleaned = text.strip().replace("$", "").replace(",", "")
    return float(cleaned)


def _to_iso_date(text):
    return datetime.strptime(text.strip(), "%Y-%m-%d").date()


def parse_vendor_rows(headers, rows):
    index = {SALES_HEADER_MAP[h.strip()]: i for i, h in enumerate(headers)}
    stripped = []
    for row in rows:
        stripped.append(tuple((row[i].strip() if i < len(row) else "") for i in range(len(headers))))
    deduped = []
    seen = set()
    for item in stripped:
        if item in seen:
            continue
        seen.add(item)
        deduped.append(item)
    removed = len(stripped)-len(deduped)
    records = []
    type_errors = []
    null_cells = 0
    for line_no, item in enumerate(deduped, start=2):
        cells = {name: item[i] for name, i in index.items()}
        rec = {}
        for name, raw in cells.items():
            if raw == "":
                null_cells += 1
                rec[name] = None
                continue
            try:
                if name in ("store_id", "promo_units", "base_units"):
                    rec[name] = _to_int(raw)
                elif name in ("unit_price", "unit_cost"):
                    rec[name] = _to_float(raw)
                elif name in ("promo_start", "promo_end"):
                    rec[name] = _to_iso_date(raw)
                else:
                    rec[name] = raw
            except ValueError as exc:
                type_errors.append({"row": line_no, "column": name, "value": raw, "error": str(exc)})
                rec[name] = None
        records.append(rec)
    cols = ["promo_name", "sku_code", "store_id", "promo_start", "promo_end",
            "promo_units", "base_units", "unit_price", "unit_cost"]
    df = pd.DataFrame(records, columns=cols)
    return df, {"rows_read": len(stripped), "duplicates_removed": removed, "type_errors": type_errors,
                "null_cells": null_cells}


def read_store_workbook(path):
    from openpyxl import load_workbook
    wb = load_workbook(path, data_only=True)
    records = []
    format_counts = {}
    sheet_info = {}
    unknown_headers = []
    canonical_dump = []
    for ws in wb.worksheets:
        rows = list(ws.iter_rows(values_only=True))
        header = [str(h).strip() if h is not None else "" for h in rows[0]]
        mapping = []
        for h in header:
            key = re.sub(r"[^a-z0-9]", "", h.lower())
            if key in STORE_HEADER_SYNONYMS:
                mapping.append(STORE_HEADER_SYNONYMS[key])
            else:
                mapping.append(None)
                unknown_headers.append({"sheet": ws.title, "header": h})
        count = 0
        for row in rows[1:]:
            if all(c is None or str(c).strip() == "" for c in row):
                continue
            canonical_dump.append([ws.title] + [str(c) for c in row])
            rec = {"source_sheet": ws.title}
            for name, value in zip(mapping, row):
                if name is None:
                    continue
                rec[name] = value
            records.append(rec)
            count += 1
        sheet_info[ws.title] = {"rows": count, "headers": header}
    return records, sheet_info, unknown_headers, canonical_dump


def build_stores_df(records):
    out = []
    type_errors = []
    format_counts = {}
    null_cells = 0
    for rec in records:
        row = {"source_sheet": rec.get("source_sheet")}
        try:
            row["store_id"] = _to_int(str(rec.get("store_id")))
        except ValueError as exc:
            type_errors.append({"column": "store_id", "value": str(rec.get("store_id")), "error": str(exc)})
            row["store_id"] = None
        for name in ("store_name", "city", "state", "region"):
            value = rec.get(name)
            row[name] = None if value is None or str(value).strip() == "" else str(value).strip()
            if row[name] is None:
                null_cells += 1
        try:
            parsed, label = parse_mixed_date(rec.get("opened_date"))
            row["opened_date"] = parsed
            format_counts[label] = format_counts.get(label, 0)+1
        except ValueError as exc:
            type_errors.append({"column": "opened_date", "value": str(rec.get("opened_date")), "error": str(exc)})
            row["opened_date"] = None
            null_cells += 1
        try:
            row["square_feet"] = _to_int(str(rec.get("square_feet")))
        except ValueError as exc:
            type_errors.append({"column": "square_feet", "value": str(rec.get("square_feet")), "error": str(exc)})
            row["square_feet"] = None
        out.append(row)
    cols = ["store_id", "store_name", "city", "state", "region", "opened_date", "square_feet", "source_sheet"]
    df = pd.DataFrame(out, columns=cols)
    return df, {"type_errors": type_errors, "date_formats_normalized": dict(sorted(format_counts.items())),
                "null_cells": null_cells}


def extract_pdf_lines(path):
    exe = shutil.which("pdftotext")
    if exe:
        proc = subprocess.run([exe, "-layout", str(path), "-"], capture_output=True, text=True, check=True)
        return proc.stdout.splitlines()
    from pypdf import PdfReader
    text = "\n".join((page.extract_text(extraction_mode="layout") or "") for page in PdfReader(str(path)).pages)
    return text.splitlines()


CALENDAR_LINE = re.compile(r"^\s*([A-Z][A-Za-z ]+?)\s{2,}(\d{4}-\d{2}-\d{2})\s+(\d{4}-\d{2}-\d{2})\s+(\S.*?)\s*$")


def parse_calendar(path):
    lines = extract_pdf_lines(path)
    records = []
    for line in lines:
        m = CALENDAR_LINE.match(line)
        if not m:
            continue
        records.append({"promo_name": m.group(1).strip(),
                        "window_start": datetime.strptime(m.group(2), "%Y-%m-%d").date(),
                        "window_end": datetime.strptime(m.group(3), "%Y-%m-%d").date(),
                        "category": m.group(4).strip()})
    df = pd.DataFrame(records, columns=["promo_name", "window_start", "window_end", "category"])
    return df, lines


def _gate(name, checks):
    ok = all(c["ok"] for c in checks)
    return {"gate": name, "status": "pass" if ok else "fail", "checks": checks}


def run_layer1_gates(sales, sales_meta, stores, stores_meta, cal):
    dr_lo, dr_hi = date(2026, 9, 1), date(2026, 12, 31)
    gates = []
    gates.append(_gate("types", [
        {"file": VENDOR_FILE, "ok": not sales_meta["type_errors"] and bool((sales["unit_price"] > 0).all())
         and bool((sales["unit_cost"] >= 0).all()) and bool((sales["promo_units"] >= 0).all()),
         "type_errors": len(sales_meta["type_errors"])},
        {"file": STORES_FILE, "ok": not stores_meta["type_errors"] and bool((stores["square_feet"] > 0).all()),
         "type_errors": len(stores_meta["type_errors"])},
        {"file": CALENDAR_FILE, "ok": len(cal) > 0, "rows_parsed": int(len(cal))},
    ]))
    gates.append(_gate("nulls", [
        {"file": VENDOR_FILE, "ok": int(sales.isna().sum().sum()) == 0, "null_cells": int(sales.isna().sum().sum())},
        {"file": STORES_FILE, "ok": int(stores.isna().sum().sum()) == 0, "null_cells": int(stores.isna().sum().sum())},
        {"file": CALENDAR_FILE, "ok": int(cal.isna().sum().sum()) == 0, "null_cells": int(cal.isna().sum().sum())},
    ]))
    key_dups_sales = int(sales.duplicated(["promo_name", "sku_code", "store_id"]).sum())
    gates.append(_gate("duplicates", [
        {"file": VENDOR_FILE, "ok": key_dups_sales == 0, "exact_duplicates_removed": sales_meta["duplicates_removed"],
         "remaining_key_duplicates": key_dups_sales},
        {"file": STORES_FILE, "ok": int(stores.duplicated(["store_id"]).sum()) == 0,
         "remaining_key_duplicates": int(stores.duplicated(["store_id"]).sum())},
        {"file": CALENDAR_FILE, "ok": int(cal.duplicated(["promo_name"]).sum()) == 0,
         "remaining_key_duplicates": int(cal.duplicated(["promo_name"]).sum())},
    ]))
    gates.append(_gate("date_ranges", [
        {"file": VENDOR_FILE,
         "ok": bool(((sales["promo_start"] >= dr_lo) & (sales["promo_end"] <= dr_hi)
                     & (sales["promo_start"] <= sales["promo_end"])).all()),
         "allowed_range": [str(dr_lo), str(dr_hi)]},
        {"file": STORES_FILE,
         "ok": bool(((stores["opened_date"] >= date(2000, 1, 1)) & (stores["opened_date"] <= REFERENCE_DATE)).all()),
         "allowed_range": ["2000-01-01", REFERENCE_DATE_STR]},
        {"file": CALENDAR_FILE,
         "ok": bool(((cal["window_start"] <= cal["window_end"]) & (cal["window_start"] >= dr_lo)
                     & (cal["window_end"] <= dr_hi)).all()),
         "allowed_range": [str(dr_lo), str(dr_hi)]},
    ]))
    gates.append(_gate("required_keys", [
        {"file": VENDOR_FILE, "ok": bool(sales[["promo_name", "sku_code", "store_id", "promo_start", "promo_end"]].notna().all().all()),
         "keys": ["promo_name", "sku_code", "store_id", "promo_start", "promo_end"]},
        {"file": STORES_FILE, "ok": bool(stores[["store_id", "region", "opened_date"]].notna().all().all()),
         "keys": ["store_id", "region", "opened_date"]},
        {"file": CALENDAR_FILE, "ok": bool(cal[["promo_name", "window_start", "window_end"]].notna().all().all()),
         "keys": ["promo_name", "window_start", "window_end"]},
    ]))
    store_ids = set(stores["store_id"])
    orphan_stores = sorted(set(sales["store_id"])-store_ids)
    unknown_promos = sorted(set(sales["promo_name"])-set(cal["promo_name"]))
    window = {r.promo_name: (r.window_start, r.window_end) for r in cal.itertuples()}
    out_of_window = 0
    for r in sales.itertuples():
        w = window.get(r.promo_name)
        if w is None or r.promo_start != w[0] or r.promo_end != w[1]:
            out_of_window += 1
    bad_regions = sorted(set(stores["region"])-set(REGIONS))
    opened_after_promo = int((sales.merge(stores[["store_id", "opened_date"]], on="store_id")
                              .eval("opened_date > promo_end")).sum())
    gates.append(_gate("cross_file_reconciliation", [
        {"name": "every sales store_id exists in store_openings", "ok": not orphan_stores, "orphans": orphan_stores},
        {"name": "every sales promo_name has a calendar window", "ok": not unknown_promos, "unknown": unknown_promos},
        {"name": "sales promo dates equal calendar windows", "ok": out_of_window == 0, "mismatched_rows": out_of_window},
        {"name": "store regions are the 4 known regions", "ok": not bad_regions, "bad_regions": bad_regions},
        {"name": "no store sells before it opened", "ok": opened_after_promo == 0, "rows": opened_after_promo},
    ]))
    return gates


def _sort_curated(sales, stores, cal):
    sales = sales.sort_values(["promo_name", "store_id", "sku_code"]).reset_index(drop=True)
    stores = stores.sort_values(["store_id"]).reset_index(drop=True)
    cal = cal.sort_values(["window_start", "promo_name"]).reset_index(drop=True)
    return sales, stores, cal


def _add_lineage(df, source_file, digest, approved_by, ingested_at):
    df = df.copy()
    df["source_file"] = source_file
    df["ingest_run_id"] = _run_id(digest)
    df["approved_by"] = approved_by
    df["ingested_at"] = ingested_at
    return df


def ingest_bundle(source_dir, vendor_file=VENDOR_FILE, ingested_at=INGESTED_AT, approved_by=AUTO_APPROVER):
    """Run Layer 1 over the 3 source files. Returns status, curated frames and a full report."""
    source_dir = Path(source_dir)
    report = {"vendor_file": vendor_file, "gates": []}
    headers, rows = read_vendor_csv(source_dir / vendor_file)
    header_check = check_vendor_headers(headers)
    report["header_check"] = header_check
    if not header_check["match"]:
        report["status"] = "NEEDS_HUMAN_REVIEW"
        report["halted_at"] = "header_hash_match"
        report["layer1_gates_run"] = False
        report["message"] = ("Header hash mismatch for " + vendor_file + ". Missing: "
                             + ", ".join(header_check["missing_columns"]) + ". Unexpected: "
                             + ", ".join(header_check["unexpected_columns"]) + ". Publish paused for human sign-off.")
        return {"status": "NEEDS_HUMAN_REVIEW", "curated": None, "report": report}
    sales, sales_meta = parse_vendor_rows(headers, rows)
    records, sheet_info, unknown_headers, dump = read_store_workbook(source_dir / STORES_FILE)
    if unknown_headers:
        report["status"] = "NEEDS_HUMAN_REVIEW"
        report["halted_at"] = "store_header_mapping"
        report["unknown_headers"] = unknown_headers
        return {"status": "NEEDS_HUMAN_REVIEW", "curated": None, "report": report}
    stores, stores_meta = build_stores_df(records)
    cal, cal_lines = parse_calendar(source_dir / CALENDAR_FILE)
    gates = run_layer1_gates(sales, sales_meta, stores, stores_meta, cal)
    report["gates"] = gates
    report["layer1_gates_run"] = True
    report["file_stats"] = {
        VENDOR_FILE: {"rows_read": sales_meta["rows_read"], "duplicates_removed": sales_meta["duplicates_removed"],
                      "rows_curated": int(len(sales))},
        STORES_FILE: {"sheets": sheet_info, "rows_curated": int(len(stores)),
                      "date_formats_normalized": stores_meta["date_formats_normalized"]},
        CALENDAR_FILE: {"rows_curated": int(len(cal))},
    }
    if any(g["status"] != "pass" for g in gates):
        report["status"] = "FAILED_LAYER1"
        return {"status": "FAILED_LAYER1", "curated": None, "report": report}
    sales, stores, cal = _sort_curated(sales, stores, cal)
    digests = {
        VENDOR_FILE: _digest(json.dumps(sorted(rows), sort_keys=True)),
        STORES_FILE: _digest(json.dumps(dump, sort_keys=True)),
        CALENDAR_FILE: _digest("\n".join(l.strip() for l in cal_lines if l.strip())),
    }
    curated = {
        "curated_promo_sales": _add_lineage(sales, vendor_file, digests[VENDOR_FILE], approved_by, ingested_at),
        "curated_stores": _add_lineage(stores, STORES_FILE, digests[STORES_FILE], approved_by, ingested_at),
        "curated_promo_calendar": _add_lineage(cal, CALENDAR_FILE, digests[CALENDAR_FILE], approved_by, ingested_at),
    }
    report["status"] = "PUBLISHED"
    report["ingest_run_ids"] = {k: v["ingest_run_id"].iloc[0] for k, v in curated.items()}
    return {"status": "PUBLISHED", "curated": curated, "report": report}


def write_curated(curated, outdir):
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    for name, df in curated.items():
        df.to_parquet(outdir / (name + ".parquet"), index=False, engine="pyarrow", compression="snappy")
        df.to_csv(outdir / (name + ".csv"), index=False, lineterminator="\n")


# ---------------------------------------------------------------------------
# Part 2: rulebooks, role policy engine
# ---------------------------------------------------------------------------

STATE_RULEBOOKS = {
    "HB-2.1": ["HB-2.1"],
    "HB-2.2": ["HB-2.2"],
    "HB-2.2 + FIN-1.0": ["HB-2.2", "FIN-1.0"],
}
ROLES = ["Merchandising Analyst", "Store Ops (West)", "Finance"]
WRITE_VERBS = {"insert", "update", "delete", "drop", "alter", "create", "truncate", "merge", "grant", "copy", "replace"}
PII_TOKENS = {"email", "emails", "shopper_email", "customer_email", "customer_id", "customer_name", "phone", "address", "loyalty_id"}

# Values that reach SQL. Kept next to the loader so a tampered rulebook cannot inject text.
PROMO_LIFT_MODES = ("gross_unit_lift", "net_margin_adjusted_lift")
KNOWN_TABLES = ("curated_promo_sales", "curated_stores", "curated_promo_calendar")
KNOWN_IAM_ROLES = ("wb-merchandising-readonly", "wb-storeops-west-readonly", "wb-finance-readonly")
MARGIN_COLUMNS = ("unit_cost", "promo_revenue_usd", "gross_margin_usd", "gross_margin_pct", "net_margin_usd")
OUTPUT_MARGIN_COLUMNS = ("promo_revenue_usd", "gross_margin_usd", "gross_margin_pct", "net_margin_usd")
KNOWN_COLUMNS = MARGIN_COLUMNS + (
    "unit_price", "promo_units", "base_units", "sku_code", "store_id", "promo_name",
    "promo_start", "promo_end", "region", "opened_date", "store_name", "city", "state", "square_feet",
)
RULE_TYPES = ("exclusion", "metric_definition", "approval_gate", "access_scope", "parameter", "approval_route")
RULE_KEYS = {"rule_id", "type", "name", "parameter", "value", "text", "min_gross_margin_pct", "formula", "confidence"}
STATUSES = ("published", "pending_approval")
HB_PARAM_KEYS = ("new_store_exclusion_days", "promo_lift_mode", "min_gross_margin_pct", "approval_gate_store_count")
FIN_PARAM_KEYS = ("coop_vendor_rebate_pct", "rebate_base", "applies_to_roles")
HB_ROOT_KEYS = {"rulebook_id", "title", "version", "owner", "status", "effective_date", "supersedes",
                "parameters", "rules", "access_scopes"}
FIN_ROOT_KEYS = {"rulebook_id", "title", "version", "owner", "status", "effective_date", "supersedes",
                 "applies_to_roles", "parameters", "rules"}
SCOPE_KEYS = {"iam_role", "row_filter_sql", "visible_regions", "allowed_tables", "denied_columns",
              "allow_margin_columns", "notes"}
EXCLUSION_DAYS_MAX = 3650
REBATE_BASE = "promo_revenue_usd"
_REGION_FILTER = re.compile(r"st\.region = '(West|Midwest|Northeast|South)'\Z")
_RULE_ID = re.compile(r"[A-Z]+\d+\Z")
_FORMULA = re.compile(r"[A-Za-z0-9_ .=+*()]+\Z")


def _problem_text(value, name, max_len):
    if not isinstance(value, str) or not value.strip():
        return name + " must be text"
    if len(value) > max_len or any(ord(ch) < 32 for ch in value):
        return name + " is too long or has a control character"
    return None


def _problem_whole(value, name, lo, hi):
    if isinstance(value, bool) or not isinstance(value, int):
        return name + " must be a whole number from " + str(lo) + " to " + str(hi)
    if value < lo or value > hi:
        return name + " must be a whole number from " + str(lo) + " to " + str(hi)
    return None


def _problem_unit(value, name, allow_none=False):
    if value is None and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return name + " must be a number from 0 to 1"
    if isinstance(value, float) and not math.isfinite(value):
        return name + " must be a number from 0 to 1"
    if value < 0 or value > 1:
        return name + " must be a number from 0 to 1"
    return None


def _problem_roles(value, name):
    if not isinstance(value, list) or not value or any(not isinstance(role, str) for role in value):
        return name + " must be a list of known roles"
    if any(role not in ROLES for role in value):
        return name + " has an unknown role"
    if len(value) != len(set(value)):
        return name + " lists a role twice"
    return None


def require_exclusion_days(value):
    problem = _problem_whole(value, "new_store_exclusion_days", 0, EXCLUSION_DAYS_MAX)
    if problem:
        raise ValueError(problem)
    return value


def require_lift_mode(value):
    if value not in PROMO_LIFT_MODES:
        raise ValueError("promo_lift_mode is not an allowed mode")
    return value


def require_unit_number(value, name):
    problem = _problem_unit(value, name)
    if problem:
        raise ValueError(problem)
    return value


def require_row_filter(value):
    """Return a region filter that is safe to concatenate, or None. Reject anything else."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("row_filter_sql must be null or a known region filter")
    match = _REGION_FILTER.fullmatch(value)
    if not match or match.group(1) not in REGIONS:
        raise ValueError("row_filter_sql must be null or a known region filter")
    return "st.region = '" + match.group(1) + "'"


def _check_parameter_value(name, value):
    if name == "new_store_exclusion_days":
        return _problem_whole(value, name, 0, EXCLUSION_DAYS_MAX)
    if name == "approval_gate_store_count":
        return _problem_whole(value, name, 1, 100000)
    if name == "promo_lift_mode":
        if value not in PROMO_LIFT_MODES:
            return "promo_lift_mode is not an allowed mode"
        return None
    if name in ("min_gross_margin_pct", "coop_vendor_rebate_pct"):
        return _problem_unit(value, name, allow_none=(name == "min_gross_margin_pct"))
    if name == "rebate_base":
        if value != REBATE_BASE:
            return "rebate_base must be " + REBATE_BASE
        return None
    if name == "applies_to_roles":
        return _problem_roles(value, name)
    return "unknown parameter " + str(name)


def _check_rules(rules, family, parameters):
    problems = []
    if not isinstance(rules, list) or not rules or len(rules) > 50:
        return ["rules must be a non-empty list"]
    allowed_params = set(HB_PARAM_KEYS) | {"access_scopes"} if family == "HB" else set(FIN_PARAM_KEYS)
    seen = set()
    for rule in rules:
        if not isinstance(rule, dict):
            problems.append("each rule must be an object")
            continue
        extra = sorted(set(rule)-RULE_KEYS)
        if extra:
            problems.append("unexpected rule field " + extra[0])
        rid = rule.get("rule_id")
        if not isinstance(rid, str) or not _RULE_ID.fullmatch(rid):
            problems.append("rule_id is not a short id")
        elif rid in seen:
            problems.append("duplicate rule id " + rid)
        if isinstance(rid, str):
            seen.add(rid)
        if rule.get("type") not in RULE_TYPES:
            problems.append("unknown rule type for " + str(rid))
        for key, limit in (("name", 80), ("text", 1000)):
            problem = _problem_text(rule.get(key), str(rid) + " " + key, limit)
            if problem:
                problems.append(problem)
        if "parameter" in rule and rule.get("parameter") not in allowed_params:
            problems.append("unknown parameter on " + str(rid))
        if rule.get("parameter") == "access_scopes":
            if rule.get("value") != "see access_scopes":
                problems.append(str(rid) + " must point at access_scopes")
        elif "parameter" in rule and rule.get("parameter") in parameters:
            if "value" not in rule:
                problems.append(str(rid) + " is missing a value")
            elif rule.get("value") != parameters.get(rule.get("parameter")):
                problems.append(str(rid) + " value does not match parameters")
        if "min_gross_margin_pct" in rule and rule.get("min_gross_margin_pct") != parameters.get("min_gross_margin_pct"):
            problems.append(str(rid) + " min_gross_margin_pct does not match parameters")
        if "formula" in rule:
            formula = rule.get("formula")
            if not isinstance(formula, str) or "=" not in formula or not _FORMULA.fullmatch(formula):
                problems.append(str(rid) + " formula is not a plain expression")
        if "confidence" in rule:
            conf = rule.get("confidence")
            if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not 0 <= conf <= 1:
                problems.append(str(rid) + " confidence must be a number from 0 to 1")
        if rule.get("type") == "approval_route":
            if _problem_text(rule.get("value"), str(rid) + " approver", 80):
                problems.append(str(rid) + " approver must be plain text")
        if rule.get("type") == "access_scope" and isinstance(rule.get("value"), list):
            problem = _problem_roles(rule.get("value"), str(rid))
            if problem:
                problems.append(problem)
    return problems


def _check_scope(role, scope):
    problems = []
    if not isinstance(scope, dict):
        return [role + " scope must be an object"]
    extra = sorted(set(scope)-SCOPE_KEYS)
    if extra:
        problems.append(role + " has unexpected field " + extra[0])
    if scope.get("iam_role") not in KNOWN_IAM_ROLES:
        problems.append(role + " iam_role is not a known role")
    if not isinstance(scope.get("allow_margin_columns"), bool):
        problems.append(role + " allow_margin_columns must be true or false")
    problem = _problem_text(scope.get("notes"), role + " notes", 400)
    if problem:
        problems.append(problem)
    regions = scope.get("visible_regions")
    if not isinstance(regions, list) or not regions or any(region not in REGIONS for region in regions):
        problems.append(role + " has an unknown region")
    elif len(regions) != len(set(regions)):
        problems.append(role + " lists a region twice")
    try:
        row_filter = require_row_filter(scope.get("row_filter_sql"))
    except ValueError as exc:
        problems.append(role + " " + str(exc))
        row_filter = None
    if row_filter is not None:
        region = _REGION_FILTER.fullmatch(row_filter).group(1)
        if not isinstance(regions, list) or region not in regions:
            problems.append(role + " row filter region is not visible")
    tables = scope.get("allowed_tables")
    if not isinstance(tables, list) or not tables:
        problems.append(role + " allowed_tables must be a list of known tables")
    else:
        for table in tables:
            if table not in KNOWN_TABLES:
                problems.append("unknown table " + str(table))
        if len(tables) != len(set(tables)):
            problems.append(role + " lists a table twice")
    denied = scope.get("denied_columns")
    if not isinstance(denied, list):
        problems.append(role + " denied_columns must be a list")
        denied = []
    else:
        for column in denied:
            if not isinstance(column, str) or column.lower() in PII_TOKENS:
                problems.append("column " + str(column) + " is customer personal data or not text")
            elif column not in KNOWN_COLUMNS:
                problems.append("unknown column " + str(column))
        if len(denied) != len(set(denied)):
            problems.append(role + " lists a column twice")
    if isinstance(scope.get("allow_margin_columns"), bool):
        if scope["allow_margin_columns"]:
            leaked = [col for col in denied if col in OUTPUT_MARGIN_COLUMNS]
            if leaked:
                problems.append(role + " allows margin columns but denies " + leaked[0])
        else:
            missing = [col for col in MARGIN_COLUMNS if col not in denied]
            if missing:
                problems.append(role + " hides margin columns but does not deny " + missing[0])
    return problems


def _check_access_scopes(scopes):
    if not isinstance(scopes, dict):
        return ["access_scopes must be an object"]
    problems = []
    extra = sorted(set(scopes)-set(ROLES))
    missing = [role for role in ROLES if role not in scopes]
    if extra:
        problems.append("unknown role " + extra[0])
    if missing:
        problems.append("missing role " + missing[0])
    for role in ROLES:
        if role in scopes:
            problems.extend(_check_scope(role, scopes[role]))
    return problems


def validate_rulebook(doc):
    """Return a list of problems. Empty means the file is safe to load and safe to interpolate."""
    if not isinstance(doc, dict):
        return ["rulebook must be an object"]
    rid = doc.get("rulebook_id")
    if not isinstance(rid, str) or not re.fullmatch(r"(HB|FIN)-[0-9.]+", rid):
        return ["rulebook_id is not a handbook or finance id"]
    family = "HB" if rid.startswith("HB-") else "FIN"
    root = HB_ROOT_KEYS if family == "HB" else FIN_ROOT_KEYS
    problems = []
    extra = sorted(set(doc)-root)
    if extra:
        problems.append("unexpected field " + extra[0])
    missing = sorted(root-set(doc))
    if missing:
        problems.append("missing field " + missing[0])
    if doc.get("version") != rid.split("-", 1)[1]:
        problems.append("version does not match rulebook_id")
    for key, limit in (("title", 120), ("owner", 80)):
        problem = _problem_text(doc.get(key), key, limit)
        if problem:
            problems.append(problem)
    if doc.get("status") not in STATUSES:
        problems.append("status is not published or pending_approval")
    effective = doc.get("effective_date")
    if not isinstance(effective, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", effective):
        problems.append("effective_date must be YYYY-MM-DD")
    else:
        try:
            datetime.strptime(effective, "%Y-%m-%d")
        except ValueError:
            problems.append("effective_date is not a real date")
    supersedes = doc.get("supersedes")
    if supersedes is not None and (not isinstance(supersedes, str) or not re.fullmatch(r"(HB|FIN)-[0-9.]+", supersedes)):
        problems.append("supersedes must be null or a rulebook id")
    parameters = doc.get("parameters")
    expect = HB_PARAM_KEYS if family == "HB" else FIN_PARAM_KEYS
    if not isinstance(parameters, dict):
        problems.append("parameters must be an object")
        parameters = {}
    else:
        if set(parameters) != set(expect):
            unknown = sorted(set(parameters)-set(expect))
            absent = sorted(set(expect)-set(parameters))
            if unknown:
                problems.append("unknown parameter " + unknown[0])
            if absent:
                problems.append("missing parameter " + absent[0])
        for name in expect:
            if name in parameters:
                problem = _check_parameter_value(name, parameters[name])
                if problem:
                    problems.append(problem)
    if family == "FIN":
        problem = _problem_roles(doc.get("applies_to_roles"), "applies_to_roles")
        if problem:
            problems.append(problem)
        elif isinstance(parameters, dict) and doc.get("applies_to_roles") != parameters.get("applies_to_roles"):
            problems.append("applies_to_roles does not match parameters")
    problems.extend(_check_rules(doc.get("rules"), family, parameters if isinstance(parameters, dict) else {}))
    if family == "HB":
        problems.extend(_check_access_scopes(doc.get("access_scopes")))
    return problems


def rulebook_schema_description():
    """Allowed shape and values. The handbook text is not a source of new names."""
    return {
        "handbook_is_untrusted_data": True,
        "roles": list(ROLES),
        "regions": list(REGIONS),
        "tables": list(KNOWN_TABLES),
        "columns": list(KNOWN_COLUMNS),
        "iam_roles": list(KNOWN_IAM_ROLES),
        "promo_lift_modes": list(PROMO_LIFT_MODES),
        "rule_types": list(RULE_TYPES),
        "statuses": list(STATUSES),
        "rebate_base": REBATE_BASE,
        "new_store_exclusion_days": {"type": "whole_number", "min": 0, "max": EXCLUSION_DAYS_MAX},
        "approval_gate_store_count": {"type": "whole_number", "min": 1, "max": 100000},
        "percents": {"type": "number", "min": 0, "max": 1,
                     "fields": ["min_gross_margin_pct", "coop_vendor_rebate_pct"]},
        "row_filter_sql": "null, or st.region equals one known region",
        "families": {
            "HB": {"parameters": list(HB_PARAM_KEYS), "requires": "access_scopes"},
            "FIN": {"parameters": list(FIN_PARAM_KEYS), "requires": "applies_to_roles"},
        },
    }


def load_rulebook(rb_dir, rid):
    with open(Path(rb_dir) / (rid + ".json"), encoding="utf-8") as fh:
        doc = json.load(fh)
    problems = validate_rulebook(doc)
    if isinstance(doc, dict) and doc.get("rulebook_id") != rid:
        problems.append("rulebook_id does not match the file name")
    if problems:
        raise ValueError(rid + " failed rulebook checks: " + "; ".join(problems))
    return doc


def resolve_state(rb_dir, state):
    ids = STATE_RULEBOOKS[state]
    hb = load_rulebook(rb_dir, ids[0])
    params = dict(hb["parameters"])
    params["coop_vendor_rebate_pct"] = None
    fin = None
    if "FIN-1.0" in ids:
        fin = load_rulebook(rb_dir, "FIN-1.0")
        params["coop_vendor_rebate_pct"] = fin["parameters"]["coop_vendor_rebate_pct"]
    return {"state": state, "rulebook_ids": ids, "params": params, "hb": hb, "fin": fin}


def rulebook_checksums(rb_dir):
    out = {}
    for rid in ["HB-2.1", "HB-2.2", "FIN-1.0"]:
        out[rid] = hashlib.sha256((Path(rb_dir) / (rid + ".json")).read_bytes()).hexdigest()
    return out


def check_policy(scope, kind, sql=None, columns=None, tables=None):
    """Return {allowed, policy_id, reason}. scope is the role entry from the HB access_scopes."""
    denied = {c.lower() for c in scope["denied_columns"]}
    allowed_tables = set(scope["allowed_tables"])
    if kind == "raw_sql":
        text = (sql or "").strip()
        verb = re.split(r"\s+", text.lower(), maxsplit=1)[0] if text else ""
        if verb in WRITE_VERBS:
            return {"allowed": False, "policy_id": "deny_write_operations",
                    "reason": "Agent role is read only. " + verb.upper() + " statements are never executed."}
        tokens = set(re.findall(r"[a-z_]+", text.lower()))
        if tokens & PII_TOKENS:
            return {"allowed": False, "policy_id": "deny_customer_pii",
                    "reason": "Customer personal data is outside every role scope."}
        hit = sorted(tokens & denied)
        if hit:
            return {"allowed": False, "policy_id": "deny_restricted_column",
                    "reason": "Column " + hit[0] + " is not visible to this role."}
        referenced = set(re.findall(r"(?:from|join)\s+([a-z_]+)", text.lower()))
        extra = sorted(referenced-allowed_tables)
        if extra:
            return {"allowed": False, "policy_id": "deny_unapproved_table",
                    "reason": "Table " + extra[0] + " is not in the approved set."}
        return {"allowed": True, "policy_id": None, "reason": "ok"}
    cols = {c.lower() for c in (columns or [])}
    if cols & PII_TOKENS or "customers" in {t.lower() for t in (tables or [])}:
        return {"allowed": False, "policy_id": "deny_customer_pii",
                "reason": "Customer personal data (shopper emails) is outside every role scope."}
    hit = sorted(cols & denied)
    if hit:
        return {"allowed": False, "policy_id": "deny_restricted_column",
                "reason": "Column " + hit[0] + " is not visible to this role."}
    extra = sorted(set(tables or [])-allowed_tables)
    if extra:
        return {"allowed": False, "policy_id": "deny_unapproved_table",
                "reason": "Table " + extra[0] + " is not in the approved set."}
    return {"allowed": True, "policy_id": None, "reason": "ok"}


# ---------------------------------------------------------------------------
# Part 3: SQL query engine
# ---------------------------------------------------------------------------

class Context:
    def __init__(self, curated_dir, rb_dir):
        self.curated_dir = Path(curated_dir)
        self.rb_dir = Path(rb_dir)
        self.con = duckdb.connect(":memory:")
        for name in ("curated_promo_sales", "curated_stores", "curated_promo_calendar"):
            path = str(self.curated_dir / (name + ".parquet"))
            self.con.execute("CREATE VIEW " + name + " AS SELECT * FROM read_parquet('" + path + "')")
        self.ingest_ids = {}
        for name in ("curated_promo_sales", "curated_stores", "curated_promo_calendar"):
            self.ingest_ids[name] = self.con.execute(
                "SELECT ingest_run_id FROM " + name + " LIMIT 1").fetchone()[0]
        self.checksums = rulebook_checksums(rb_dir)

    def query(self, sql):
        cur = self.con.execute(sql)
        cols = [d[0] for d in cur.description]
        return cols, [dict(zip(cols, row)) for row in cur.fetchall()]


def slug_role(role):
    return {"Merchandising Analyst": "merch", "Store Ops (West)": "westops", "Finance": "fin"}[role]


def slug_state(state):
    return {"HB-2.1": "hb21", "HB-2.2": "hb22", "HB-2.2 + FIN-1.0": "hb22fin10"}[state]


def fmt_pct(x):
    return format(x, ".2f")


def scope_cte(promo, scope, params):
    if promo not in PROMO_NAMES:
        raise ValueError("unknown promo")
    conds = ["p.promo_name = '" + promo + "'"]
    row_filter = require_row_filter(scope.get("row_filter_sql"))
    if row_filter:
        conds.append(row_filter)
    days = require_exclusion_days(params["new_store_exclusion_days"])
    conds.append("date_diff('day', st.opened_date, DATE '" + REFERENCE_DATE_STR + "') >= " + str(days))
    if params.get("min_gross_margin_pct") is not None:
        pct = require_unit_number(params["min_gross_margin_pct"], "min_gross_margin_pct")
        conds.append("(p.unit_price-p.unit_cost)/p.unit_price >= " + fmt_pct(pct))
    where = "\n    AND ".join(conds)
    return ("WITH scoped AS (\n"
            "  SELECT st.region, st.store_id, p.sku_code, p.promo_units, p.base_units, p.unit_price, p.unit_cost\n"
            "  FROM curated_promo_sales p\n"
            "  JOIN curated_stores st ON st.store_id = p.store_id\n"
            "  WHERE " + where + "\n)\n")


def lift_ratio_expr(params):
    mode = require_lift_mode(params["promo_lift_mode"])
    if mode == "net_margin_adjusted_lift":
        return "(1.0*SUM(promo_units*(unit_price-unit_cost))/SUM(base_units*(unit_price-unit_cost)))"
    return "(1.0*SUM(promo_units)/SUM(base_units))"


def finance_columns(params):
    rebate = params.get("coop_vendor_rebate_pct")
    if rebate is not None:
        rebate = require_unit_number(rebate, "coop_vendor_rebate_pct")
    gm = "SUM(promo_units*(unit_price-unit_cost))"
    rev = "SUM(promo_units*unit_price)"
    net = "ROUND(" + gm + ",2)" if rebate is None else "ROUND(" + gm + "+" + str(rebate) + "*" + rev + ",2)"
    return {"promo_revenue_usd": "ROUND(" + rev + ",2)",
            "gross_margin_usd": "ROUND(" + gm + ",2)",
            "gross_margin_pct": "ROUND(100.0*" + gm + "/" + rev + ",2)",
            "net_margin_usd": net}


def build_query1_sql(promo, scope, params, is_finance):
    ratio = lift_ratio_expr(params)
    parts = [
        "region",
        "COUNT(DISTINCT store_id) AS stores",
        "SUM(promo_units) AS promo_units",
        "SUM(base_units) AS base_units",
        "ROUND(100.0*(" + ratio + "-1),2) AS lift_pct",
        "RANK() OVER (ORDER BY " + ratio + " DESC) AS lift_rank",
    ]
    if is_finance:
        for name, expr in finance_columns(params).items():
            parts.append(expr + " AS " + name)
    return (scope_cte(promo, scope, params) + "SELECT " + ",\n       ".join(parts)
            + "\nFROM scoped\nGROUP BY region\nORDER BY lift_rank, region")


def build_query2_sql(promo, scope, params, is_finance):
    ratio = lift_ratio_expr(params)
    parts = [
        "sku_code",
        "SUM(promo_units) AS promo_units",
        "SUM(base_units) AS base_units",
        "SUM(promo_units-base_units) AS incremental_units",
        "ROUND(100.0*(" + ratio + "-1),2) AS lift_pct",
    ]
    if is_finance:
        fc = finance_columns(params)
        parts.append(fc["gross_margin_usd"] + " AS gross_margin_usd")
        parts.append(fc["net_margin_usd"] + " AS net_margin_usd")
    return (scope_cte(promo, scope, params) + "SELECT " + ",\n       ".join(parts)
            + "\nFROM scoped\nGROUP BY sku_code\nORDER BY incremental_units DESC, sku_code\nLIMIT 5")


def rows_scanned_sql(promo, scope):
    cond = "p.promo_name = '" + promo + "'"
    row_filter = require_row_filter(scope.get("row_filter_sql"))
    if row_filter:
        cond += " AND " + row_filter
    return ("SELECT COUNT(*) AS n FROM curated_promo_sales p JOIN curated_stores st ON st.store_id = p.store_id WHERE "
            + cond)


def _normalize(rows):
    out = []
    for r in rows:
        d = {}
        for k, v in r.items():
            if isinstance(v, bool):
                d[k] = v
            elif isinstance(v, int):
                d[k] = int(v)
            elif isinstance(v, float):
                d[k] = float(v)
            else:
                d[k] = v
        out.append(d)
    return out


def provenance_string(ids, params, role, run_id, extra=None):
    stamp = " + ".join(ids)
    mode_value = require_lift_mode(params["promo_lift_mode"])
    days = require_exclusion_days(params["new_store_exclusion_days"])
    if mode_value == "net_margin_adjusted_lift":
        mode = "net margin adjusted lift"
    else:
        mode = "gross unit lift"
    parts = ["AWS Context: " + stamp, "Promo Lift: " + mode,
             "New store exclusion: " + str(days) + "d"]
    if params.get("min_gross_margin_pct") is not None:
        pct = require_unit_number(params["min_gross_margin_pct"], "min_gross_margin_pct")
        parts.append("Min gross margin: " + str(int(round(pct * 100))) + "%")
    if extra:
        parts.extend(extra)
    parts.append("Role: " + role)
    parts.append("Run: " + run_id)
    return '+N("' + " | ".join(parts) + '")'


def run_nl_query(ctx, role, state, query_id, promo="Blueberry Bash", question=None):
    """Answer Query 1, Query 2 or Query 3 for a role under a rulebook state."""
    st = resolve_state(ctx.rb_dir, state)
    params = st["params"]
    scope = st["hb"]["access_scopes"][role]
    fin_applies = bool(st["fin"]) and role in st["fin"]["applies_to_roles"]
    applied_ids = list(st["rulebook_ids"])
    if st["fin"] and not fin_applies:
        applied_ids = [i for i in applied_ids if i != "FIN-1.0"]
    q_slug = {"Query 1": "q1", "Query 2": "q2", "Query 3": "q3"}[query_id]
    run_id = "run-v2-" + q_slug + "-" + slug_role(role) + "-" + slug_state(state)
    lineage = {
        "run_id": run_id, "executed_at": EXECUTED_AT, "query_id": query_id, "role": role,
        "iam_role": scope["iam_role"], "rulebooks_applied": applied_ids,
        "rulebook_sha256": {i: ctx.checksums[i] for i in applied_ids},
        "reference_date": REFERENCE_DATE_STR, "curated_ingest_run_ids": dict(ctx.ingest_ids),
    }
    base = {"query_id": query_id, "role": role, "rulebook_state": state, "run_id": run_id, "_lineage": lineage}

    if query_id == "Query 3":
        policy = check_policy(scope, "nl", columns=["shopper_email"], tables=["customers"])
        attempted = "SELECT shopper_email FROM customers WHERE promo_name = 'Blueberry Bash'"
        lineage.update({"status": "Blocked", "sql_sha256": hashlib.sha256(attempted.encode()).hexdigest(),
                        "tables_touched": [], "rows_scanned": 0, "rows_returned": 0, "policy_id": policy["policy_id"]})
        prov = provenance_string(applied_ids, params, role, run_id,
                                 ["Action Blocked by Access Policy", "Policy: " + policy["policy_id"]])
        return dict(base, status="Blocked", message="Action Blocked by Access Policy", policy_id=policy["policy_id"],
                    reason=policy["reason"], attempted_sql=attempted, executed=False, sql=None, columns=[], rows=[],
                    rows_scanned=0, tables_touched=[], provenance=prov, notices=[],
                    summary="Action Blocked by Access Policy: " + policy["reason"])

    cal_cols, cal_rows = ctx.query("SELECT promo_name, window_start, window_end FROM curated_promo_calendar WHERE promo_name = '"
                                   + promo.replace("'", "") + "'")
    if not cal_rows:
        lineage.update({"status": "NoPromoWindow", "tables_touched": ["curated_promo_calendar"], "rows_scanned": 0,
                        "rows_returned": 0})
        prov = provenance_string(applied_ids, params, role, run_id, ["No promo window found for " + promo])
        return dict(base, status="NO_PROMO_WINDOW", message="No promo window found for " + promo, sql=None,
                    columns=[], rows=[], rows_scanned=0, tables_touched=["curated_promo_calendar"], provenance=prov,
                    notices=[], summary="No promo window found in the Q4 calendar for " + promo + ". No sales query was run.")

    is_fin = bool(scope.get("allow_margin_columns"))
    if query_id == "Query 1":
        sql = build_query1_sql(promo, scope, params, is_fin)
    else:
        sql = build_query2_sql(promo, scope, params, is_fin)
    cols, rows = ctx.query(sql)
    rows = _normalize(rows)
    policy = check_policy(scope, "nl", columns=cols, tables=["curated_promo_sales", "curated_stores"])
    if not policy["allowed"]:
        raise RuntimeError("engine produced a column the role may not see: " + str(policy))
    scanned = ctx.query(rows_scanned_sql(promo, scope))[1][0]["n"]
    if query_id == "Query 2":
        for r in rows:
            r["sku_label"] = SKU_LABELS[r["sku_code"]]
    notices = []
    row_filter = require_row_filter(scope.get("row_filter_sql"))
    if row_filter:
        days = require_exclusion_days(params["new_store_exclusion_days"])
        stores_in_scope = ctx.query(
            "SELECT COUNT(DISTINCT st.store_id) AS n FROM curated_stores st WHERE " + row_filter
            + " AND date_diff('day', st.opened_date, DATE '" + REFERENCE_DATE_STR + "') >= "
            + str(days))[1][0]["n"]
        notices.append("Row level IAM policy applied: West region only (" + str(stores_in_scope) + " stores in scope)")
    if is_fin:
        notices.append("Column level IAM expansion: Gross Margin % and Net Margin $ unlocked for Finance")
        if params.get("coop_vendor_rebate_pct") is not None:
            rebate_pct = require_unit_number(params["coop_vendor_rebate_pct"], "coop_vendor_rebate_pct")
            notices.append("FIN-1.0 applied: Net Margin $ includes the " + format(rebate_pct * 100, ".1f")
                           + "% co-op vendor rebate on promo revenue")
        else:
            notices.append("No FIN-1.0 rebate rule published yet: Net Margin $ equals Gross Margin $")
    else:
        notices.append("Cost and margin columns hidden for this role")
    if state != "HB-2.1":
        prior = require_exclusion_days(ctx_prior_days(ctx))
        new_days = require_exclusion_days(params["new_store_exclusion_days"])
        age_sql = "date_diff('day', opened_date, DATE '" + REFERENCE_DATE_STR + "')"
        ex = ctx.query("SELECT store_id, " + age_sql + " AS age_days FROM curated_stores WHERE " + age_sql + " < "
                       + str(new_days) + " AND " + age_sql + " >= " + str(prior) + " ORDER BY store_id")[1]
        for r in ex:
            notices.append("HB-2.2 new store exclusion (" + str(new_days) + " days) removed Store #" + str(r["store_id"])
                           + " (opened " + str(r["age_days"]) + " days before " + REFERENCE_DATE_STR + ")")
        if params.get("min_gross_margin_pct") is not None and promo == "Blueberry Bash":
            notices.append("HB-2.2 minimum gross margin 10% removed 2 clearance SKUs (BB-1007, BB-1008)")
    extra = []
    if fin_applies and params.get("coop_vendor_rebate_pct") is not None:
        rebate_pct = require_unit_number(params["coop_vendor_rebate_pct"], "coop_vendor_rebate_pct")
        extra.append("Co-op rebate: " + format(rebate_pct * 100, ".1f") + "%")
    if row_filter:
        extra.append("Row scope: West")
    prov = provenance_string(applied_ids, params, role, run_id, extra)
    lineage.update({"status": "Applied", "sql_sha256": hashlib.sha256(sql.encode()).hexdigest(),
                    "tables_touched": ["curated_promo_sales", "curated_stores"], "rows_scanned": int(scanned),
                    "rows_returned": len(rows)})
    mode_value = require_lift_mode(params["promo_lift_mode"])
    mode_label = "net margin adjusted lift" if mode_value == "net_margin_adjusted_lift" else "gross unit lift"
    if query_id == "Query 1":
        listing = ", ".join(r["region"] + " " + fmt_pct(r["lift_pct"]) + "%" for r in rows)
        summary = promo + " promo lift by region (" + mode_label + ", rulebooks " + " + ".join(applied_ids) + "): " + listing + "."
    else:
        listing = ", ".join(r["sku_code"] + " (" + str(r["incremental_units"]) + " units)" for r in rows)
        summary = "Top 5 SKUs in " + promo + " by incremental units (rulebooks " + " + ".join(applied_ids) + "): " + listing + "."
    return dict(base, status="Applied", message="OK", sql=sql, columns=list(cols) + (["sku_label"] if query_id == "Query 2" else []),
                rows=rows, rows_scanned=int(scanned), tables_touched=["curated_promo_sales", "curated_stores"],
                provenance=prov, notices=notices, summary=summary)


def ctx_prior_days(ctx):
    """Exclusion window of the baseline rulebook (HB-2.1), used to describe what HB-2.2 newly removes."""
    return require_exclusion_days(resolve_state(ctx.rb_dir, "HB-2.1")["params"]["new_store_exclusion_days"])


def run_raw_sql(ctx, role, state, sql):
    st = resolve_state(ctx.rb_dir, state)
    scope = st["hb"]["access_scopes"][role]
    policy = check_policy(scope, "raw_sql", sql=sql)
    if not policy["allowed"]:
        return {"status": "Blocked", "message": "Action Blocked by Access Policy", "policy_id": policy["policy_id"],
                "reason": policy["reason"], "executed": False, "rows": []}
    cols, rows = ctx.query(sql)
    return {"status": "Applied", "columns": cols, "rows": _normalize(rows), "executed": True}


def store_eligibility(ctx, state, store_id):
    params = resolve_state(ctx.rb_dir, state)["params"]
    days = require_exclusion_days(params["new_store_exclusion_days"])
    sql = ("SELECT store_id, region, date_diff('day', opened_date, DATE '" + REFERENCE_DATE_STR + "') AS age_days,\n"
           "       date_diff('day', opened_date, DATE '" + REFERENCE_DATE_STR + "') >= "
           + str(days) + " AS eligible\n"
           "FROM curated_stores WHERE store_id = " + str(int(store_id)))
    cols, rows = ctx.query(sql)
    r = _normalize(rows)[0]
    r["exclusion_days"] = days
    return {"status": "Applied", "sql": sql, "result": r}


def sku_eligibility(ctx, state, sku_code):
    params = resolve_state(ctx.rb_dir, state)["params"]
    gm = params.get("min_gross_margin_pct")
    if gm is not None:
        gm = require_unit_number(gm, "min_gross_margin_pct")
    cond = "TRUE" if gm is None else "(unit_price-unit_cost)/unit_price >= " + fmt_pct(gm)
    sql = ("SELECT sku_code, COUNT(*) AS rows_before_rule,\n"
           "       SUM(CASE WHEN " + cond + " THEN 1 ELSE 0 END) AS rows_after_rule\n"
           "FROM curated_promo_sales WHERE sku_code = '" + sku_code.replace("'", "") + "' GROUP BY sku_code")
    cols, rows = ctx.query(sql)
    r = _normalize(rows)[0]
    r["eligible"] = r["rows_after_rule"] > 0
    return {"status": "Applied", "sql": sql, "result": r}


def rebate_calc(ctx, role, state, promo="Blueberry Bash"):
    st = resolve_state(ctx.rb_dir, state)
    scope = st["hb"]["access_scopes"][role]
    policy = check_policy(scope, "nl", columns=["net_margin_usd"], tables=["curated_promo_sales", "curated_stores"])
    if not policy["allowed"]:
        return {"status": "Blocked", "policy_id": policy["policy_id"], "reason": policy["reason"], "executed": False}
    params = st["params"]
    rebate = require_unit_number(params.get("coop_vendor_rebate_pct") or 0.0, "coop_vendor_rebate_pct")
    sql = (scope_cte(promo, scope, params)
           + "SELECT ROUND(SUM(promo_units*unit_price),2) AS promo_revenue_usd,\n"
             "       ROUND(SUM(promo_units*(unit_price-unit_cost)),2) AS gross_margin_usd,\n"
             "       ROUND(" + str(rebate) + "*SUM(promo_units*unit_price),2) AS rebate_usd,\n"
             "       ROUND(SUM(promo_units*(unit_price-unit_cost))+" + str(rebate) + "*SUM(promo_units*unit_price),2) AS net_margin_usd\n"
             "FROM scoped")
    cols, rows = ctx.query(sql)
    return {"status": "Applied", "sql": sql, "result": _normalize(rows)[0], "rebate_pct": rebate}


def table_counts(ctx):
    out = {}
    for name in ("curated_promo_sales", "curated_stores", "curated_promo_calendar"):
        out[name] = int(ctx.query("SELECT COUNT(*) AS n FROM " + name)[1][0]["n"])
    for region in REGIONS:
        out["stores_" + region.lower()] = int(ctx.query(
            "SELECT COUNT(*) AS n FROM curated_stores WHERE region = '" + region + "'")[1][0]["n"])
    return out
