"""Call a deployed runtime with SigV4 or a bearer token."""

from __future__ import annotations

import argparse
import json
import urllib.request
import uuid

from common import region, real_env


def _session(value: str | None) -> str:
    session = value or str(uuid.uuid4())
    if len(session) < 33:
        session = (session + ("0" * 33))[:33]
    return session


def invoke_sigv4(prompt: str, session: str) -> str:
    import boto3

    client = boto3.client("bedrock-agentcore", region_name=region())
    response = client.invoke_agent_runtime(
        agentRuntimeArn=real_env("AGENT_RUNTIME_ARN"),
        runtimeSessionId=session,
        payload=json.dumps({"prompt": prompt}).encode("utf-8"),
        contentType="application/json",
        accept="application/json",
    )
    body = response["response"].read()
    return body.decode("utf-8")


def invoke_jwt(prompt: str) -> str:
    url = real_env("AGENT_RUNTIME_URL")
    token = real_env("AGENT_JWT")
    request = urllib.request.Request(
        url,
        data=json.dumps({"prompt": prompt}).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request) as response:
        return response.read().decode("utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Invoke AgenticWorkbook on AgentCore.")
    parser.add_argument("--prompt", required=True)
    parser.add_argument("--auth", choices=("sigv4", "jwt"), default="sigv4")
    parser.add_argument("--session")
    args = parser.parse_args()
    if args.auth == "sigv4":
        text = invoke_sigv4(args.prompt, _session(args.session))
    else:
        text = invoke_jwt(args.prompt)
    print(text)


if __name__ == "__main__":
    main()
