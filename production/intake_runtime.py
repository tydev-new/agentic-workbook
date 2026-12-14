"""AgentCore runtime entry point for the intake agent.

Payload: {"bucket": "...", "key": "incoming/vendor_promos_q4.csv"}. The runtime reads the file and the
store and calendar files next to it, runs the intake agent and the plain code gate, and returns the
review. It has read only access to the raw bucket and cannot publish. auto_publish is off here so a
confident fix stays PROPOSED_FIX in this response. The ingestion Lambda publishes that fix with the
curated write it already has, unless INTAKE_REQUIRE_APPROVAL is set on the Lambda.
"""
from __future__ import annotations

import tempfile
from pathlib import Path

import boto3
from bedrock_agentcore.runtime import BedrockAgentCoreApp

import intake_agent as ia
import v2_core as core

app = BedrockAgentCoreApp()


@app.entrypoint
def invoke(payload, context=None):
    body = payload if isinstance(payload, dict) else {}
    bucket, key = str(body.get("bucket") or ""), str(body.get("key") or "")
    if not bucket or not key.endswith(".csv"):
        return {"status": "NEEDS_HUMAN_REVIEW", "reasons": ["bad request: bucket and csv key required"]}
    name = key.rsplit("/", 1)[-1]
    prefix = key[:len(key)-len(name)]
    work = Path(tempfile.mkdtemp(prefix="aw-intake-"))
    s3 = boto3.client("s3")
    local = work / name
    s3.download_file(bucket, key, str(local))
    bundle = work / "bundle"
    bundle.mkdir()
    for other in (core.STORES_FILE, core.CALENDAR_FILE):
        s3.download_file(bucket, prefix + other, str(bundle / other))
    review = ia.run_intake(local, bundle_dir=bundle, mappings_path=work / "approved_mappings.json",
                           auto_publish=False)
    review.pop("file_path", None)
    review["source_key"] = key
    return review


if __name__ == "__main__":
    app.run()
