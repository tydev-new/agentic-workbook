"""Thin S3 trigger. Schema checks and curated writes stay in v2_core."""

from __future__ import annotations

import json
import os
import shutil
import urllib.parse
import uuid
from pathlib import Path

import boto3
import v2_core

INCOMING_PREFIX = os.environ.get("INCOMING_PREFIX", "incoming/")
QUARANTINE_PREFIX = os.environ.get("QUARANTINE_PREFIX", "quarantine/")
SOURCE_FILES = (v2_core.VENDOR_FILE, v2_core.STORES_FILE, v2_core.CALENDAR_FILE)


def _s3():
    return boto3.client("s3")


def handler(event, context):
    for record in event.get("Records", []):
        bucket = record["s3"]["bucket"]["name"]
        key = urllib.parse.unquote_plus(record["s3"]["object"]["key"])
        if not key.startswith(INCOMING_PREFIX) or key.endswith("/"):
            continue
        try:
            process_object(bucket, key)
        except Exception as exc:
            print("ingestion failed", type(exc).__name__)
            quarantine(bucket, key, {
                "status": "NEEDS_HUMAN_REVIEW",
                "error": str(exc)[:500],
            })
    return {"status": "ok"}


def process_object(bucket, key):
    base = key.rsplit("/", 1)[-1]
    prefix = key[:-len(base)]
    local_dir = Path("/tmp/landing")
    local_dir.mkdir(parents=True, exist_ok=True)
    local = local_dir / base
    _s3().download_file(bucket, key, str(local))

    if base.lower().endswith(".csv"):
        headers, _rows = v2_core.read_vendor_csv(local)
        check = v2_core.check_vendor_headers(headers)
        if not check["match"]:
            report = {
                "status": "NEEDS_HUMAN_REVIEW",
                "halted_at": "header_hash_match",
                "header_check": check,
            }
            review = ask_intake_agent(bucket, key)
            if review is not None:
                # The agent only proposes. The file stays in quarantine until an owner approves.
                report["intake_agent"] = review
                if review.get("status") == "PROPOSED_FIX":
                    report["status"] = "PROPOSED_FIX"
            quarantine(bucket, key, report)
            return

    names = list_basenames(bucket, prefix)
    if not all(name in names for name in SOURCE_FILES):
        print("waiting for full bundle")
        return

    bundle = Path("/tmp/v2-bundle")
    if bundle.exists():
        shutil.rmtree(bundle)
    bundle.mkdir(parents=True)
    for name in SOURCE_FILES:
        _s3().download_file(bucket, names[name], str(bundle / name))

    result = v2_core.ingest_bundle(bundle)
    status = result["status"]
    if status != "PUBLISHED":
        report = dict(result.get("report") or {})
        report["status"] = status
        quarantine(bucket, key, report)
        return

    publish(result["curated"])
    print("published", status)


def ask_intake_agent(bucket, key):
    """Invoke the intake agent runtime on AgentCore when INTAKE_AGENT_RUNTIME_ARN is set."""
    arn = os.environ.get("INTAKE_AGENT_RUNTIME_ARN", "")
    if not arn:
        return None
    try:
        client = boto3.client("bedrock-agentcore")
        resp = client.invoke_agent_runtime(
            agentRuntimeArn=arn,
            runtimeSessionId="aw-intake-" + uuid.uuid4().hex,
            payload=json.dumps({"bucket": bucket, "key": key}).encode("utf-8"),
            contentType="application/json",
            accept="application/json",
        )
        return json.loads(resp["response"].read().decode("utf-8"))
    except Exception as exc:
        print("intake agent failed", type(exc).__name__)
        return {"status": "NEEDS_HUMAN_REVIEW", "reasons": ["intake agent call failed: " + str(exc)[:300]]}


def list_basenames(bucket, prefix):
    names = {}
    token = None
    while True:
        kwargs = {"Bucket": bucket, "Prefix": prefix}
        if token:
            kwargs["ContinuationToken"] = token
        page = _s3().list_objects_v2(**kwargs)
        for item in page.get("Contents", []):
            base = item["Key"].rsplit("/", 1)[-1]
            if base:
                names[base] = item["Key"]
        if not page.get("IsTruncated"):
            return names
        token = page.get("NextContinuationToken")


def quarantine(bucket, key, report):
    relative = key[len(INCOMING_PREFIX):] if key.startswith(INCOMING_PREFIX) else key
    dest = QUARANTINE_PREFIX + relative
    _s3().copy_object(Bucket=bucket, Key=dest, CopySource={"Bucket": bucket, "Key": key})
    _s3().put_object(
        Bucket=bucket,
        Key=dest + ".review.json",
        Body=json.dumps(report, default=str).encode("utf-8"),
        ContentType="application/json",
    )
    print("quarantined", report.get("status"))


def publish(curated):
    out = Path("/tmp/v2-curated")
    if out.exists():
        shutil.rmtree(out)
    v2_core.write_curated(curated, out)
    bucket = os.environ["CURATED_BUCKET"]
    for path in out.iterdir():
        if path.suffix == ".parquet":
            dest = path.stem + "/" + path.name
        else:
            dest = "csv/" + path.name
        _s3().upload_file(str(path), bucket, dest)
