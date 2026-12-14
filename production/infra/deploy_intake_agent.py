#!/usr/bin/env python3
"""Create or update the intake agent AgentCore runtime and its role.

Build the package first (Linux arm64 wheels for Python 3.13):

    python3 -m pip install --target /tmp/aw-intake-build \
      --platform manylinux2014_aarch64 --platform manylinux_2_28_aarch64 \
      --python-version 3.13 --implementation cp --only-binary=:all: \
      strands-agents bedrock-agentcore boto3 pandas pyarrow duckdb openpyxl pypdf
    cp production/v2_core.py production/intake_agent.py production/intake_runtime.py /tmp/aw-intake-build/

Then run this script with DEMO_BUCKET set. It zips the folder, uploads it, creates the role
aw-v2-intake-agent (Bedrock model calls, read only on the raw bucket incoming/ prefix, logs),
and creates or updates the runtime aw_v2_intake_agent with IAM SigV4 inbound auth. The runtime
ARN is written to the file given by --out, not printed.
"""
from __future__ import annotations

import argparse
import json
import os
import time
import zipfile
from pathlib import Path

import boto3

NAME = "aw_v2_intake_agent"
ROLE = "aw-v2-intake-agent"


def build_zip(src, dest):
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(Path(src).rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                z.write(path, path.relative_to(src))
    return dest


def ensure_role(iam, account, region, raw_bucket):
    trust = {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Principal": {"Service": "bedrock-agentcore.amazonaws.com"}, "Action": "sts:AssumeRole",
        "Condition": {"StringEquals": {"aws:SourceAccount": account},
                      "ArnLike": {"aws:SourceArn": "arn:aws:bedrock-agentcore:" + region + ":" + account + ":*"}}}]}
    policy = {"Version": "2012-10-17", "Statement": [
        {"Sid": "InvokeModels", "Effect": "Allow",
         "Action": ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
         "Resource": ["arn:aws:bedrock:*::foundation-model/*", "arn:aws:bedrock:*:" + account + ":inference-profile/*"]},
        {"Sid": "ReadIncoming", "Effect": "Allow", "Action": "s3:GetObject",
         "Resource": "arn:aws:s3:::" + raw_bucket + "/incoming/*"},
        {"Sid": "Logs", "Effect": "Allow",
         "Action": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams",
                    "logs:DescribeLogGroups"],
         "Resource": "arn:aws:logs:" + region + ":" + account + ":log-group:/aws/bedrock-agentcore/runtimes/*"},
        {"Sid": "Traces", "Effect": "Allow",
         "Action": ["xray:PutTraceSegments", "xray:PutTelemetryRecords", "cloudwatch:PutMetricData"], "Resource": "*"},
        {"Sid": "WorkloadIdentity", "Effect": "Allow",
         "Action": ["bedrock-agentcore:GetWorkloadAccessToken", "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                    "bedrock-agentcore:GetWorkloadAccessTokenForUserId"],
         "Resource": "arn:aws:bedrock-agentcore:" + region + ":" + account + ":workload-identity-directory/default*"},
    ]}
    try:
        arn = iam.create_role(RoleName=ROLE, AssumeRolePolicyDocument=json.dumps(trust),
                              Description="AgenticWorkbook V2 intake agent runtime")["Role"]["Arn"]
        time.sleep(10)
    except iam.exceptions.EntityAlreadyExistsException:
        arn = iam.get_role(RoleName=ROLE)["Role"]["Arn"]
    iam.put_role_policy(RoleName=ROLE, PolicyName="IntakeAgent", PolicyDocument=json.dumps(policy))
    return arn


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default="/tmp/aw-intake-build")
    ap.add_argument("--out", required=True, help="JSON file for the runtime ARN and status")
    args = ap.parse_args()
    region = os.environ.get("AWS_REGION", "us-east-1")
    session = boto3.session.Session(region_name=region)
    account = session.client("sts").get_caller_identity()["Account"]
    bucket = os.environ["DEMO_BUCKET"]
    raw_bucket = "agentic-workbook-v2-raw-" + account + "-" + region
    key = "agentcore/" + NAME + "/deployment.zip"
    session.client("s3").upload_file(str(build_zip(args.src, "/tmp/aw-intake-agent.zip")), bucket, key)
    role = ensure_role(session.client("iam"), account, region, raw_bucket)
    ac = session.client("bedrock-agentcore-control")
    kw = dict(agentRuntimeArtifact={"codeConfiguration": {"code": {"s3": {"bucket": bucket, "prefix": key}},
                                                          "runtime": "PYTHON_3_13",
                                                          "entryPoint": ["intake_runtime.py"]}},
              roleArn=role, networkConfiguration={"networkMode": "PUBLIC"},
              protocolConfiguration={"serverProtocol": "HTTP"},
              environmentVariables={"MODEL_ID": os.environ.get("MODEL_ID", "us.anthropic.claude-haiku-5-5")},
              description="AgenticWorkbook V2 intake agent. Proposes header mappings only.")
    existing = [r for r in ac.list_agent_runtimes()["agentRuntimes"] if r["agentRuntimeName"] == NAME]
    for attempt in range(6):
        try:
            if existing:
                rid = existing[0]["agentRuntimeId"]
                ac.update_agent_runtime(agentRuntimeId=rid, **kw)
            else:
                rid = ac.create_agent_runtime(agentRuntimeName=NAME, **kw)["agentRuntimeId"]
            break
        except ac.exceptions.ValidationException as exc:
            if "role" not in str(exc).lower() or attempt == 5:
                raise
            time.sleep(10)
    for _ in range(90):
        got = ac.get_agent_runtime(agentRuntimeId=rid)
        if got["status"] not in ("CREATING", "UPDATING"):
            break
        time.sleep(10)
    Path(args.out).write_text(json.dumps({"agentRuntimeArn": got["agentRuntimeArn"], "status": got["status"],
                                          "failureReason": got.get("failureReason")}, indent=1), encoding="utf-8")
    print("status", got["status"], (got.get("failureReason") or "")[:300])


if __name__ == "__main__":
    main()
