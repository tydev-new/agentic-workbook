#!/usr/bin/env python3
"""Intake agent for vendor files whose headers do not match the schema registry.

The agent can only read and propose. Plain code in this module decides the status:

* PROPOSED_FIX: every expected column is mapped with enough confidence and all six
  Layer 1 gates pass on the transformed file. Plain code then publishes it, unless
  INTAKE_REQUIRE_APPROVAL is on (or require_approval is passed). The published status
  is AUTO_PUBLISHED.
* NEEDS_HUMAN_REVIEW: anything else. This is the catch all, including an agent that
  hits its step cap, leaves a column unresolved, or fails a check. It waits for a person.

approve() is the only manual publish path. Auto publish uses that same path: re-run the
checks, call v2_core.ingest_bundle with approved_by set, and save the mapping so the
same vendor header signature is applied next time (checks still re-run).
"""
from __future__ import annotations

import csv
import json
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import v2_core as core

HERE = Path(__file__).resolve().parent
ING = HERE / "ingestion"
MAPPINGS_PATH = ING / "approved_mappings.json"
DEFAULT_MODEL_ID = "us.anthropic.claude-haiku-5-5"

CONFIDENCE_MIN = 0.8
MAX_TOOL_CALLS = 12
SAMPLE_ROWS = 5
DRY_RUN_ROWS = 20
AUTO_APPROVER = "system:intake_agent_auto"
AUTO_REASON = "all columns >= " + str(CONFIDENCE_MIN) + " confidence, all six checks passed"
_APPROVAL_ON = {"1", "true", "yes", "on"}

EXPECTED_HEADERS = list(core.SALES_HEADER_MAP.keys())
CANDIDATE_DATE_FORMATS = ["%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%Y/%m/%d", "%b %d, %Y", "%d-%b-%Y", "%m-%d-%Y"]
SCALABLE_TARGETS = {"Unit Price", "Unit Cost"}
DATE_TARGETS = {"Promo Start", "Promo End"}
TRANSFORM_TYPES = {"none", "date", "scale"}

EXPECTED_SCHEMA = {
    "Promo Start": {"curated_column": "promo_start", "type": "date", "format": "YYYY-MM-DD"},
    "Promo End": {"curated_column": "promo_end", "type": "date", "format": "YYYY-MM-DD"},
    "SKU Code": {"curated_column": "sku_code", "type": "string", "format": "like BB-1001"},
    "Store ID": {"curated_column": "store_id", "type": "integer", "format": "store number"},
    "Promo Units": {"curated_column": "promo_units", "type": "integer", "format": "units sold during the promo"},
    "Base Units": {"curated_column": "base_units", "type": "integer", "format": "baseline units before the promo"},
    "Unit Price": {"curated_column": "unit_price", "type": "decimal", "format": "US dollars"},
    "Unit Cost": {"curated_column": "unit_cost", "type": "decimal", "format": "US dollars"},
    "Promo Name": {"curated_column": "promo_name", "type": "string", "format": "promotion name"},
}


def now_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def approval_required(explicit=None):
    """True when a new layout must wait for a person. Default is off.

    An explicit True or False wins. Otherwise INTAKE_REQUIRE_APPROVAL is read.
    The values 1, true, yes, and on turn the wait on. A saved mapping still loads.
    """
    if isinstance(explicit, bool):
        return explicit
    if explicit is not None:
        return str(explicit).strip().lower() in _APPROVAL_ON
    return str(os.environ.get("INTAKE_REQUIRE_APPROVAL", "")).strip().lower() in _APPROVAL_ON


def auto_approved_by():
    return AUTO_APPROVER + " (" + AUTO_REASON + ")"


# ---------------------------------------------------------------------------
# Deterministic helpers shared by the tools, the gate, and approve()
# ---------------------------------------------------------------------------

def infer_column(values):
    values = [v.strip() for v in values if v.strip()]
    if not values:
        return {"type": "empty"}
    if all(re.fullmatch(r"\d+", v.replace(",", "")) for v in values):
        return {"type": "integer", "min": min(int(v.replace(",", "")) for v in values),
                "max": max(int(v.replace(",", "")) for v in values)}
    if all(re.fullmatch(r"\$?\d+(\.\d+)?", v.replace(",", "")) for v in values):
        nums = [float(v.replace("$", "").replace(",", "")) for v in values]
        return {"type": "decimal", "min": min(nums), "max": max(nums)}
    formats = [f for f in CANDIDATE_DATE_FORMATS if all(_parses(v, f) for v in values)]
    if formats:
        return {"type": "date", "formats_that_parse_every_value": formats}
    return {"type": "string", "distinct_values": len(set(values))}


def _parses(text, fmt):
    try:
        datetime.strptime(text, fmt)
        return True
    except ValueError:
        return False


def file_profile(path):
    headers, rows = core.read_vendor_csv(path)
    headers = [h.strip() for h in headers]
    columns = {}
    for i, h in enumerate(headers):
        columns[h] = infer_column([r[i] if i < len(r) else "" for r in rows])
    return {
        "file": Path(path).name,
        "rows": len(rows),
        "headers": headers,
        "header_signature": core.header_hash(headers),
        "sample_rows": [dict(zip(headers, [c.strip() for c in r])) for r in rows[:SAMPLE_ROWS]],
        "inferred_columns": columns,
    }


def validate_proposal(proposal, headers):
    """Structural checks only. Returns a list of problems (empty means well formed)."""
    problems = []
    if not isinstance(proposal, dict):
        return ["proposal must be an object"]
    cols = proposal.get("columns")
    if not isinstance(cols, list):
        return ["columns must be a list"]
    seen_targets = set()
    for c in cols:
        if not isinstance(c, dict):
            problems.append("each column entry must be an object")
            continue
        src, tgt = c.get("source"), c.get("target")
        tr = c.get("transform") or {"type": "none"}
        if src not in headers:
            problems.append("source not in file: " + repr(src))
        if tgt not in EXPECTED_HEADERS:
            problems.append("target not in schema: " + repr(tgt))
        if tgt in seen_targets:
            problems.append("target mapped twice: " + repr(tgt))
        seen_targets.add(tgt)
        if tr.get("type") not in TRANSFORM_TYPES:
            problems.append("transform not allowed for " + repr(tgt) + ": " + repr(tr.get("type")))
        if tr.get("type") == "date":
            if tgt not in DATE_TARGETS:
                problems.append("date transform only for date targets: " + repr(tgt))
            if tr.get("format") not in CANDIDATE_DATE_FORMATS:
                problems.append("unknown date format for " + repr(tgt))
        if tr.get("type") == "scale":
            if tgt not in SCALABLE_TARGETS:
                problems.append("scale only for price and cost: " + repr(tgt))
            if tr.get("factor") not in (0.01, 1, 100):
                problems.append("scale factor must be 0.01, 1 or 100 for " + repr(tgt))
        conf = c.get("confidence")
        if not isinstance(conf, (int, float)) or not 0 <= conf <= 1:
            problems.append("confidence must be a number from 0 to 1 for " + repr(tgt))
        if not str(c.get("reason") or "").strip():
            problems.append("reason required for " + repr(tgt))
    return problems


def _convert(value, transform):
    value = value.strip()
    kind = (transform or {}).get("type", "none")
    if kind == "date" and value:
        return datetime.strptime(value, transform["format"]).strftime("%Y-%m-%d")
    if kind == "scale" and value:
        return format(float(value.replace("$", "").replace(",", "")) * transform["factor"], ".2f")
    return value


def apply_mapping(proposal, headers, rows, limit=None):
    """Return canonical rows (expected header order) and conversion errors."""
    headers = [h.strip() for h in headers]
    by_target = {c["target"]: c for c in proposal.get("columns", [])}
    out, errors = [], []
    for n, row in enumerate(rows[:limit] if limit else rows, start=2):
        cells = dict(zip(headers, row))
        canon = []
        for tgt in EXPECTED_HEADERS:
            c = by_target.get(tgt)
            if c is None:
                canon.append("")
                continue
            raw = cells.get(c["source"], "")
            try:
                canon.append(_convert(raw, c.get("transform")))
            except ValueError as exc:
                errors.append({"row": n, "target": tgt, "value": raw.strip(), "error": str(exc)})
                canon.append(raw.strip())
        out.append(canon)
    return out, errors


def run_six_checks(canon_rows, bundle_dir=ING):
    """Run the existing six Layer 1 gates with the transformed vendor rows."""
    bundle_dir = Path(bundle_dir)
    sales, sales_meta = core.parse_vendor_rows(EXPECTED_HEADERS, canon_rows)
    records, _info, unknown, _dump = core.read_store_workbook(bundle_dir / core.STORES_FILE)
    stores, stores_meta = core.build_stores_df(records)
    cal, _lines = core.parse_calendar(bundle_dir / core.CALENDAR_FILE)
    gates = core.run_layer1_gates(sales, sales_meta, stores, stores_meta, cal)
    return [{"gate": g["gate"], "status": g["status"],
             "failed": [c for c in g["checks"] if not c["ok"]]} for g in gates]


# ---------------------------------------------------------------------------
# Plain code gate. The agent never sets the status.
# ---------------------------------------------------------------------------

def evaluate_proposal(proposal, file_path, bundle_dir=ING, agent_notes="", step_cap_hit=False):
    headers, rows = core.read_vendor_csv(file_path)
    headers = [h.strip() for h in headers]
    proposal = proposal or {"columns": [], "unresolved": []}
    reasons = []
    if step_cap_hit:
        reasons.append("agent hit the step cap of " + str(MAX_TOOL_CALLS) + " tool calls")
    problems = validate_proposal(proposal, headers)
    reasons.extend(problems)
    mapped = {c.get("target"): c for c in proposal.get("columns", []) if isinstance(c, dict)}
    unresolved = sorted(set(EXPECTED_HEADERS).difference(mapped))
    for tgt in unresolved:
        reasons.append("no source column for " + tgt)
    low = sorted(t for t, c in mapped.items()
                 if isinstance(c.get("confidence"), (int, float)) and c["confidence"] < CONFIDENCE_MIN)
    for tgt in low:
        reasons.append("confidence below " + str(CONFIDENCE_MIN) + " for " + tgt)
    checks, conversion_errors = [], []
    if not problems:
        canon, conversion_errors = apply_mapping(proposal, headers, rows)
        if conversion_errors:
            reasons.append(str(len(conversion_errors)) + " values failed conversion")
        checks = run_six_checks(canon, bundle_dir)
        failed = [c["gate"] for c in checks if c["status"] != "pass"]
        if failed:
            reasons.append("checks failed: " + ", ".join(failed))
    status = "PROPOSED_FIX" if not reasons else "NEEDS_HUMAN_REVIEW"
    return {
        "file": Path(file_path).name,
        "header_signature": core.header_hash(headers),
        "status": status,
        "reasons": reasons,
        "unresolved_columns": unresolved,
        "low_confidence_columns": low,
        "dropped_columns": sorted(set(headers).difference(c.get("source") for c in mapped.values())),
        "conversion_errors": conversion_errors[:10],
        "checks": checks,
        "proposal": proposal,
        "agent_notes": agent_notes,
        "evaluated_at": now_utc(),
    }


# ---------------------------------------------------------------------------
# Saved mappings and the approve path
# ---------------------------------------------------------------------------

def load_mappings(path=MAPPINGS_PATH):
    path = Path(path)
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def save_mapping(signature, proposal, approved_by, path=MAPPINGS_PATH):
    data = load_mappings(path)
    data[signature] = {"columns": proposal["columns"], "approved_by": approved_by, "approved_at": now_utc()}
    Path(path).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _publish(proposal, file_path, approved_by, bundle_dir, curated_out):
    headers, rows = core.read_vendor_csv(file_path)
    canon, _errors = apply_mapping(proposal, headers, rows)
    work = Path(tempfile.mkdtemp(prefix="aw-intake-"))
    try:
        with open(work / core.VENDOR_FILE, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh, lineterminator="\n")
            w.writerow(EXPECTED_HEADERS)
            w.writerows(canon)
        for name in (core.STORES_FILE, core.CALENDAR_FILE):
            shutil.copy(Path(bundle_dir) / name, work / name)
        result = core.ingest_bundle(work, approved_by=approved_by, ingested_at=now_utc())
        if result["status"] == "PUBLISHED" and curated_out is not None:
            core.write_curated(result["curated"], curated_out)
        return result
    finally:
        shutil.rmtree(work, ignore_errors=True)


def publish_review(review, approved_by, bundle_dir=ING, curated_out=None, mappings_path=MAPPINGS_PATH,
                   include_curated=False):
    """Re-run the gate, publish through ingest_bundle, and save the mapping.

    approve() and the automatic path both use this. The agent never calls it.
    """
    if not str(approved_by or "").strip():
        raise ValueError("approved_by is required")
    file_path = review["file_path"]
    recheck = evaluate_proposal(review["proposal"], file_path, bundle_dir)
    if recheck["status"] != "PROPOSED_FIX":
        return {"status": "NEEDS_HUMAN_REVIEW", "reasons": recheck["reasons"], "published": False}
    result = _publish(review["proposal"], file_path, approved_by, bundle_dir, curated_out)
    if result["status"] != "PUBLISHED":
        return {"status": "NEEDS_HUMAN_REVIEW", "reasons": ["ingest_bundle returned " + result["status"]],
                "published": False}
    save_mapping(recheck["header_signature"], review["proposal"], approved_by, mappings_path)
    out = {"status": "PUBLISHED", "published": True, "approved_by": approved_by,
           "rows": {k: int(len(v)) for k, v in result["curated"].items()},
           "ingest_run_ids": result["report"]["ingest_run_ids"]}
    if include_curated:
        out["curated"] = result["curated"]
    return out


def approve(review, approved_by, bundle_dir=ING, curated_out=None, mappings_path=MAPPINGS_PATH):
    """Owner approval. The only manual publish path. Re-runs the checks, then publish_review."""
    if not str(approved_by or "").strip():
        raise ValueError("approved_by is required")
    if review.get("status") != "PROPOSED_FIX":
        raise ValueError("only a PROPOSED_FIX can be approved; got " + str(review.get("status")))
    return publish_review(review, approved_by, bundle_dir, curated_out, mappings_path)


def _audit(action, published, approved_by="", reason=""):
    return {"at": now_utc(), "action": action, "approved_by": approved_by, "reason": reason,
            "published": published}


def _auto_publish(review, bundle_dir, curated_out, mappings_path):
    """Publish a PROPOSED_FIX without a person. Records the decision on the review."""
    approved_by = auto_approved_by()
    done = publish_review(review, approved_by, bundle_dir=bundle_dir, curated_out=curated_out,
                          mappings_path=mappings_path)
    review["audit"] = _audit("auto_publish", bool(done.get("published")), approved_by, AUTO_REASON)
    if done.get("published"):
        review["status"] = "AUTO_PUBLISHED"
        review["approved_by"] = approved_by
        review["published"] = True
        review["rows"] = done["rows"]
        review["ingest_run_ids"] = done["ingest_run_ids"]
    else:
        review["status"] = done.get("status", "NEEDS_HUMAN_REVIEW")
        review["published"] = False
        review["reasons"] = list(review.get("reasons") or []) + list(done.get("reasons") or [])
    return review


def auto_apply(file_path, bundle_dir=ING, curated_out=None, mappings_path=MAPPINGS_PATH):
    """Apply a saved mapping for a known header signature. Returns None if none is saved."""
    headers, _rows = core.read_vendor_csv(file_path)
    sig = core.header_hash([h.strip() for h in headers])
    saved = load_mappings(mappings_path).get(sig)
    if not saved:
        return None
    proposal = {"columns": saved["columns"], "unresolved": []}
    review = evaluate_proposal(proposal, file_path, bundle_dir, agent_notes="saved mapping, no agent call")
    if review["status"] != "PROPOSED_FIX":
        review["status"] = "NEEDS_HUMAN_REVIEW"
        return review
    approver = "saved_mapping:" + sig + " approved by " + saved["approved_by"]
    result = _publish(proposal, file_path, approver, bundle_dir, curated_out)
    review["status"] = "PUBLISHED" if result["status"] == "PUBLISHED" else "NEEDS_HUMAN_REVIEW"
    review["approved_by"] = approver
    review["rows"] = {k: int(len(v)) for k, v in (result["curated"] or {}).items()}
    return review


# ---------------------------------------------------------------------------
# The agent: read and propose only
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """You are the AgenticWorkbook intake agent. A vendor file arrived with headers that do not
match the schema registry. Your job is to propose a column mapping so the file fits the expected schema.

Work in this order: read_file_profile, get_expected_schema, propose_mapping, dry_run_mapping, run_checks.
If the dry run or checks show a problem you can fix, revise the proposal once and check again.

Hard limits:
* You cannot publish or write data. You only propose. Plain code decides, and plain code publishes a confident fix.
* Never fill a missing column with a constant, a guess, or a value derived from other columns.
  If no source column carries the meaning of an expected column, list it under unresolved with a reason.
* Allowed transforms: none; date with a format from the profile; scale by 0.01 or 100 for price or cost in cents.
* Confidence is a number from 0 to 1. Use 0.9 or higher only when the header meaning and the sample values agree.
* Extra source columns that match nothing go under dropped with a reason.
* You have at most """ + str(MAX_TOOL_CALLS) + """ tool calls.

Finish with a short plain summary: what you mapped, what you could not resolve, and why."""


class IntakeSession:
    def __init__(self, file_path, bundle_dir=ING):
        self.file_path = str(file_path)
        self.bundle_dir = Path(bundle_dir)
        self.proposal = None
        self.calls = 0
        self.cap_hit = False
        self.transcript = []

    def _record(self, name, args, result):
        self.transcript.append({"step": len(self.transcript)+1, "tool": name, "input": args, "output": result})
        return result

    def _guard(self, name, args):
        self.calls += 1
        if self.calls > MAX_TOOL_CALLS:
            self.cap_hit = True
            return self._record(name, args, {"error": "tool call cap reached; stop and summarize"})
        return None

    def read_file_profile(self):
        return self._guard("read_file_profile", {}) or self._record(
            "read_file_profile", {}, file_profile(self.file_path))

    def get_expected_schema(self):
        out = {"expected_headers": EXPECTED_HEADERS, "columns": EXPECTED_SCHEMA,
               "registry_header_signature": core.vendor_registry()["header_hash"],
               "allowed_date_formats": CANDIDATE_DATE_FORMATS, "confidence_min": CONFIDENCE_MIN}
        return self._guard("get_expected_schema", {}) or self._record("get_expected_schema", {}, out)

    def propose_mapping(self, mapping):
        args = {"mapping": mapping}
        blocked = self._guard("propose_mapping", args)
        if blocked:
            return blocked
        if isinstance(mapping, str):
            try:
                mapping = json.loads(mapping)
            except ValueError:
                return self._record("propose_mapping", args, {"accepted": False, "problems": ["mapping is not JSON"]})
        headers, _rows = core.read_vendor_csv(self.file_path)
        problems = validate_proposal(mapping, [h.strip() for h in headers])
        if not problems:
            self.proposal = mapping
        return self._record("propose_mapping", args, {"accepted": not problems, "problems": problems})

    def dry_run_mapping(self):
        blocked = self._guard("dry_run_mapping", {})
        if blocked:
            return blocked
        if not self.proposal:
            return self._record("dry_run_mapping", {}, {"error": "no accepted proposal yet"})
        headers, rows = core.read_vendor_csv(self.file_path)
        canon, errors = apply_mapping(self.proposal, headers, rows, limit=DRY_RUN_ROWS)
        out = {"rows_tried": len(canon), "first_rows": [dict(zip(EXPECTED_HEADERS, r)) for r in canon[:3]],
               "conversion_errors": errors[:10],
               "empty_targets": [t for i, t in enumerate(EXPECTED_HEADERS) if all(r[i] == "" for r in canon)]}
        return self._record("dry_run_mapping", {}, out)

    def run_checks(self):
        blocked = self._guard("run_checks", {})
        if blocked:
            return blocked
        if not self.proposal:
            return self._record("run_checks", {}, {"error": "no accepted proposal yet"})
        headers, rows = core.read_vendor_csv(self.file_path)
        canon, errors = apply_mapping(self.proposal, headers, rows)
        return self._record("run_checks", {}, {"conversion_errors": len(errors),
                                               "gates": run_six_checks(canon, self.bundle_dir)})


def build_agent(session, model_id=None):
    from strands import Agent, tool
    from strands.models import BedrockModel

    @tool
    def read_file_profile() -> str:
        """Headers, row count, sample rows, and inferred types and date formats of the incoming file."""
        return json.dumps(session.read_file_profile(), default=str)

    @tool
    def get_expected_schema() -> str:
        """Expected headers from the schema registry with curated column names, types, and formats."""
        return json.dumps(session.get_expected_schema(), default=str)

    @tool
    def propose_mapping(mapping: str) -> str:
        """Submit a mapping as JSON: {"columns": [{"source", "target", "transform": {"type": "none" | "date" |
        "scale", "format"?, "factor"?}, "reason", "confidence"}], "unresolved": [{"target", "reason"}],
        "dropped": [{"source", "reason"}]}. Returns whether it is well formed."""
        return json.dumps(session.propose_mapping(mapping), default=str)

    @tool
    def dry_run_mapping() -> str:
        """Apply the accepted proposal to the first rows in memory and show converted values and errors."""
        return json.dumps(session.dry_run_mapping(), default=str)

    @tool
    def run_checks() -> str:
        """Run the six deterministic Layer 1 checks on the whole transformed file in memory."""
        return json.dumps(session.run_checks(), default=str)

    model = BedrockModel(model_id=model_id or os.environ.get("MODEL_ID", DEFAULT_MODEL_ID),
                         region_name=os.environ.get("AWS_REGION", "us-east-1"))
    return Agent(model=model, system_prompt=SYSTEM_PROMPT, callback_handler=None,
                 tools=[read_file_profile, get_expected_schema, propose_mapping, dry_run_mapping, run_checks])


def run_intake(file_path, bundle_dir=ING, agent_factory=build_agent, mappings_path=MAPPINGS_PATH,
               curated_out=None, require_approval=None, auto_publish=True):
    """Header mismatch entry point. Saved mapping first, then the agent, then the plain code gate.

    A PROPOSED_FIX is published immediately unless require_approval is set, the env var
    INTAKE_REQUIRE_APPROVAL is on, or auto_publish is False. The agent never publishes.
    """
    headers, _rows = core.read_vendor_csv(file_path)
    if core.check_vendor_headers(headers)["match"]:
        return {"file": Path(file_path).name, "status": "HEADERS_MATCH", "reasons": []}
    saved = auto_apply(file_path, bundle_dir, mappings_path=mappings_path)
    if saved is not None:
        return saved
    session = IntakeSession(file_path, bundle_dir)
    agent = agent_factory(session)
    notes, usage = "", {}
    try:
        result = agent("Resolve the header mismatch for " + Path(file_path).name + ".")
        notes = str(result).strip()
        usage = dict(getattr(result.metrics, "accumulated_usage", {}) or {})
    except Exception as exc:
        notes = "agent error: " + type(exc).__name__ + ": " + str(exc)[:300]
    review = evaluate_proposal(session.proposal, file_path, bundle_dir, agent_notes=notes,
                               step_cap_hit=session.cap_hit)
    review.update({"file_path": str(file_path), "tool_calls": session.calls, "transcript": session.transcript,
                   "usage": usage})
    if review["status"] != "PROPOSED_FIX":
        return review
    if not auto_publish:
        review["audit"] = _audit("not_published", False, reason="caller does not publish")
        return review
    if approval_required(require_approval):
        review["audit"] = _audit("held_for_approval", False,
                                 reason="INTAKE_REQUIRE_APPROVAL is on, so this new layout waits for approve()")
        return review
    return _auto_publish(review, bundle_dir, curated_out, mappings_path)


def _main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="Intake agent for vendor files with header drift.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_in = sub.add_parser("intake", help="run saved mapping or the agent, then the plain code gate")
    p_in.add_argument("file")
    p_in.add_argument("--out", required=True, help="where to write the review JSON")
    p_in.add_argument("--curated-out", help="where to write curated tables when a confident fix loads")
    p_in.add_argument("--require-approval", action="store_true",
                      help="wait for approve() on a new layout (or set INTAKE_REQUIRE_APPROVAL)")
    p_ap = sub.add_parser("approve", help="owner approval of a PROPOSED_FIX review")
    p_ap.add_argument("review")
    p_ap.add_argument("--approved-by", required=True)
    p_ap.add_argument("--curated-out", required=True)
    args = parser.parse_args(argv)
    if args.cmd == "intake":
        flag = True if args.require_approval else None
        review = run_intake(args.file, curated_out=args.curated_out, require_approval=flag)
        Path(args.out).write_text(json.dumps(review, indent=2, default=str) + "\n", encoding="utf-8")
        print(review["status"], "; ".join(review.get("reasons") or []))
        audit = review.get("audit") or {}
        if audit:
            print("audit", audit.get("action"), audit.get("approved_by") or audit.get("reason"))
    else:
        review = json.loads(Path(args.review).read_text(encoding="utf-8"))
        print(json.dumps(approve(review, args.approved_by, curated_out=args.curated_out), indent=2))


if __name__ == "__main__":
    _main()

