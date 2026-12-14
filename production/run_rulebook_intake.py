#!/usr/bin/env python3
"""Call the rulebook intake agent on Amazon Bedrock for the checked in handbooks.

Needs AWS credentials with Bedrock access, and the strands package. Not part of CI.
Does not publish. Pass --out to write the review JSON. Without --out it prints a summary.

Unit tests mock the model and do not run this script. No Bedrock run is recorded in this tree.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import rulebook_intake as ri  # noqa: E402

HANDBOOKS = ["HB-2.1.md", "HB-2.2.md", "FIN-1.0.md"]


def _blocked(exc):
    blob = (type(exc).__name__ + " " + str(exc)).lower()
    markers = ("credential", "nocredential", "unable to locate", "strands", "accessdenied", "unauthorized")
    return any(marker in blob for marker in markers)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="Propose rulebooks with Bedrock. Does not publish.")
    parser.add_argument("--out", help="optional path for the review JSON")
    parser.add_argument("handbook", nargs="*", help="handbook markdown files; default is the three checked in handbooks")
    args = parser.parse_args(argv)
    paths = [Path(item) for item in args.handbook] if args.handbook else [ri.RB / name for name in HANDBOOKS]
    runs = []
    for path in paths:
        try:
            review = ri.run_rulebook_intake(path)
        except Exception as exc:
            if _blocked(exc):
                print("Bedrock was not called (" + type(exc).__name__ + ").")
                print("Unit tests mock the model. This script needs AWS credentials and strands.")
                return 2
            print(path.name, "agent error:", type(exc).__name__)
            return 1
        score = None if not review.get("score") else review["score"]["score"]
        print(path.name, review["status"], "score:", score, "published:", review["published"],
              "flags:", [flag["code"] for flag in review["flags"]])
        review = dict(review)
        review.pop("transcript", None)
        runs.append({"handbook": path.name, "status": review["status"], "published": review["published"],
                     "score": review.get("score"), "flags": review.get("flags"), "diff": review.get("diff"),
                     "reasons": review.get("reasons")})
    doc = {"generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "model_id": ri.DEFAULT_MODEL_ID,
           "note": "Real Bedrock run only when this script is executed with credentials. Nothing is published. No run is checked in.",
           "runs": runs}
    if args.out:
        Path(args.out).write_text(json.dumps(doc, indent=2, default=str) + "\n", encoding="utf-8")
        print("wrote", args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
