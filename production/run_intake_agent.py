#!/usr/bin/env python3
"""Run the intake agent end to end against Amazon Bedrock on the two drift files.

Needs AWS credentials with Bedrock access. Not part of CI. Saved mappings and curated
output go to a temporary folder. This script writes web/public/data/v2/intake_agent_runs.json.

The file in the repo is a real run from when a confident fix waited for a person.
Running this script again would replace that record. Do not run it just to refresh the demo.
"""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import intake_agent as ia  # noqa: E402

OUT = HERE.parent / "web" / "public" / "data" / "v2" / "intake_agent_runs.json"
FILES = ["vendor_promos_q4_drift.csv", "vendor_promos_q4_renamed.csv"]


def clean(review):
    review = dict(review)
    review.pop("file_path", None)
    return review


def main():
    work = Path(tempfile.mkdtemp(prefix="aw-intake-run-"))
    maps = work / "approved_mappings.json"
    runs = []
    for name in FILES:
        path = ia.ING / name
        review = ia.run_intake(path, mappings_path=maps, curated_out=work / "curated")
        entry = {"file": name, "step": "agent_intake", "result": clean(review)}
        print(name, review["status"], "tool calls:", review.get("tool_calls"), "reasons:", review["reasons"])
        if review.get("audit"):
            print("  audit:", review["audit"].get("action"), review.get("approved_by"))
        if review["status"] == "AUTO_PUBLISHED":
            entry["auto_publish"] = {"status": review["status"], "approved_by": review.get("approved_by"),
                                     "reason": (review.get("audit") or {}).get("reason"),
                                     "rows": review.get("rows"), "audit": review.get("audit")}
            again = ia.run_intake(path, mappings_path=maps, curated_out=work / "curated")
            entry["second_upload"] = {"status": again["status"], "approved_by": again.get("approved_by"),
                                      "agent_notes": again.get("agent_notes"), "rows": again.get("rows")}
            print("  second upload:", again["status"])
        elif review["status"] == "PROPOSED_FIX":
            approved = ia.approve(review, "demo-owner", curated_out=work / "curated", mappings_path=maps)
            entry["approval"] = approved
            print("  approve:", approved["status"], approved.get("rows"))
            again = ia.run_intake(path, mappings_path=maps)
            entry["second_upload"] = {"status": again["status"], "approved_by": again.get("approved_by"),
                                      "agent_notes": again.get("agent_notes"), "rows": again.get("rows")}
            print("  second upload:", again["status"])
        runs.append(entry)
    doc = {"generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "model_id": ia.DEFAULT_MODEL_ID, "confidence_min": ia.CONFIDENCE_MIN,
           "max_tool_calls": ia.MAX_TOOL_CALLS,
           "note": "Synthetic data. Real Bedrock run of the intake agent.",
           "behavior": "A confident fix is published by plain code unless INTAKE_REQUIRE_APPROVAL is set.",
           "runs": runs}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(doc, indent=2, default=str) + "\n", encoding="utf-8")
    print("wrote", OUT.relative_to(HERE.parent))


if __name__ == "__main__":
    main()
