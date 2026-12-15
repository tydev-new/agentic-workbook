"""Deploy the SigV4 debug runtime with direct Python 3.13 code.

Omit authorizerConfiguration so AgentCore expects IAM SigV4.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from common import demo_bucket, real_env, region
from package_runtime import build_zip


def runtime_env() -> dict[str, str]:
    values = {
        "ANSWERABILITY_PILOT": os.environ.get("ANSWERABILITY_PILOT", ""),
        "MODEL_ID": os.environ.get("MODEL_ID", "us.anthropic.claude-haiku-5-5"),
        "EXECUTION_MODE": os.environ.get("EXECUTION_MODE", "local"),
        "GLUE_DATABASE": os.environ.get("GLUE_DATABASE", "merchandising"),
        "DEMO_BUCKET": os.environ.get("DEMO_BUCKET", ""),
        "AGENT_CONTEXT_ID": os.environ.get("AGENT_CONTEXT_ID", ""),
        "CONNECTION_ID": os.environ.get("CONNECTION_ID", ""),
    }
    return {key: value for key, value in values.items() if value and "<" not in value}


def artifact(bucket: str, key: str) -> dict:
    return {
        "codeConfiguration": {
            "code": {"s3": {"bucket": bucket, "prefix": key}},
            "runtime": "PYTHON_3_13",
            "entryPoint": ["main.py"],
        }
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Deploy the SigV4 AgentCore runtime.")
    parser.add_argument("--package-only", action="store_true")
    parser.add_argument("--with-dependencies", action="store_true")
    parser.add_argument("--zip", default="build/agentic-workbook-sigv4.zip")
    parser.add_argument("--name", default="agentic_workbook_sigv4")
    args = parser.parse_args()
    zip_path = build_zip(Path(args.zip), args.with_dependencies)
    print(f"package={zip_path}")
    if args.package_only:
        return
    if runtime_env().get("ANSWERABILITY_PILOT") == "1" and not args.name.endswith("_pilot"):
        parser.error("Use a separate runtime name ending in _pilot when enabling ANSWERABILITY_PILOT.")
    import boto3

    aws_region = region()
    bucket = demo_bucket()
    role = real_env("RUNTIME_ROLE_ARN")
    key = f"agentcore/{args.name}/deployment.zip"
    boto3.client("s3", region_name=aws_region).upload_file(str(zip_path), bucket, key)
    client = boto3.client("bedrock-agentcore-control", region_name=aws_region)
    created = client.create_agent_runtime(
        agentRuntimeName=args.name,
        description="AgenticWorkbook SigV4 debug runtime",
        agentRuntimeArtifact=artifact(bucket, key),
        roleArn=role,
        networkConfiguration={"networkMode": "PUBLIC"},
        environmentVariables=runtime_env(),
    )
    print(f"AGENT_RUNTIME_ARN={created.get('agentRuntimeArn', '')}")
    print(f"STATUS={created.get('status', '')}")


if __name__ == "__main__":
    main()
