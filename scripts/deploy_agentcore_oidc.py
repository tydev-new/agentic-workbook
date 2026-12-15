"""Deploy the OIDC JWT runtime with direct Python 3.13 code.

Google Apps Script tokens carry the client id in aud, so the Google path sets
allowedAudience. Entra tokens from Office.auth.getAccessToken use ENTRA_AUDIENCE
and, when set, ENTRA_CLIENT_ID as an allowed client.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from common import demo_bucket, real_env, region
from deploy_agentcore import artifact, runtime_env
from package_runtime import build_zip


def _real_id(value: str, label: str) -> str:
    text = value.strip()
    if not text or "<" in text or ">" in text:
        raise SystemExit(f"{label} is missing or still a placeholder.")
    return text


def discovery_and_authorizer(idp: str, client_id: str = "") -> dict:
    if idp == "google":
        audience = _real_id(client_id or os.environ.get("GOOGLE_OIDC_CLIENT_ID", ""), "GOOGLE_OIDC_CLIENT_ID")
        discovery = "https://accounts.google.com/.well-known/openid-configuration"
        return {
            "customJWTAuthorizer": {
                "discoveryUrl": discovery,
                "allowedAudience": [audience],
            }
        }
    if idp == "entra":
        tenant = real_env("ENTRA_TENANT_ID")
        audience = real_env("ENTRA_AUDIENCE")
        discovery = f"https://login.microsoftonline.com/{tenant}/v2.0/.well-known/openid-configuration"
        jwt = {"discoveryUrl": discovery, "allowedAudience": [audience]}
        chosen = (client_id or os.environ.get("ENTRA_CLIENT_ID", "")).strip()
        if chosen:
            jwt["allowedClients"] = [_real_id(chosen, "ENTRA_CLIENT_ID")]
        return {"customJWTAuthorizer": jwt}
    raise SystemExit("IDP must be google or entra.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Deploy the OIDC AgentCore runtime.")
    parser.add_argument("--idp", choices=("google", "entra"), default=os.environ.get("IDP", "google"))
    parser.add_argument(
        "--client-id",
        default="",
        help="OIDC client id. Google: token audience. Entra: allowed client. Overrides the matching environment variable.",
    )
    parser.add_argument("--package-only", action="store_true")
    parser.add_argument("--with-dependencies", action="store_true")
    parser.add_argument("--zip", default="build/agentic-workbook-oidc.zip")
    parser.add_argument("--name", default="agentic_workbook_oidc")
    args = parser.parse_args()
    authorizer = None if args.package_only else discovery_and_authorizer(args.idp, args.client_id)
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
        description="AgenticWorkbook OIDC runtime",
        agentRuntimeArtifact=artifact(bucket, key),
        roleArn=role,
        networkConfiguration={"networkMode": "PUBLIC"},
        environmentVariables=runtime_env(),
        authorizerConfiguration=authorizer,
    )
    print(f"AGENT_RUNTIME_ARN={created.get('agentRuntimeArn', '')}")
    print(f"STATUS={created.get('status', '')}")


if __name__ == "__main__":
    main()
