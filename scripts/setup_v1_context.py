"""Create or update the V1 AWS Context graph.

IDs come from environment variables or flags. The script never writes
account ids, context ids, or connection ids into the repository.

Required for a live run:
  AWS_REGION, AWS_ACCOUNT_ID, GLUE_DATABASE, INGESTION_ROLE_ARN

Optional:
  AGENT_CONTEXT_ID, CONNECTION_ID, ONTOLOGY_ID, DATA_ACCESS_ROLE_ARN
  POLICY_PATH (defaults to context/v1/policy.json)
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

try:
    from common import ROOT, account_id, real_env, region
except ImportError:
    from scripts.common import ROOT, account_id, real_env, region

DEFAULT_POLICY = ROOT / "context" / "v1" / "policy.json"
DEFAULT_ONTOLOGY = ROOT / "context" / "v1" / "ontology.ttl"


def _sv(value: str) -> dict:
    return {"stringValue": value}


def _wait_task(client, agent_id: str, task_id: str, seconds: int = 180) -> str:
    deadline = time.time() + seconds
    status = ""
    while time.time() < deadline:
        current = client.get_task(agentContextId=agent_id, taskId=task_id)
        status = current.get("status", "")
        if status in {"SUCCEEDED", "FAILED", "CANCELLED"}:
            return status
        time.sleep(3)
    return status


def _wait_active(client, agent_id: str, seconds: int = 180) -> str:
    deadline = time.time() + seconds
    status = ""
    while time.time() < deadline:
        status = client.get_agent_context(agentContextId=agent_id).get("status", "")
        if status in {"ACTIVE", "FAILED"}:
            return status
        time.sleep(5)
    return status


def load_policy(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def bind_sql(sql: str, account: str, aws_region: str, database: str) -> str:
    return (
        (sql or "")
        .replace("<ACCOUNT_ID>", account)
        .replace("<REGION>", aws_region)
        .replace("<GLUE_DATABASE>", database)
    )


def verified_queries(policy: dict, account: str, aws_region: str, database: str) -> list[dict]:
    items = []
    for template_id, spec in (policy.get("templates") or {}).items():
        items.append(
            {
                "question": spec.get("question") or f"Template for official {template_id}",
                "sql": bind_sql(str(spec.get("sql") or ""), account, aws_region, database),
            }
        )
    return items


def metric_operations(policy: dict) -> list[dict]:
    ops = []
    for metric_id, spec in (policy.get("metrics") or {}).items():
        ops.append(
            {
                "put": {
                    "entity": {"nodeId": f"metric:{metric_id}"},
                    "properties": {
                        "nodeType": _sv("AWS::CONTEXT::METRIC"),
                        "metricId": _sv(metric_id),
                        "name": _sv(metric_id),
                        "formula": _sv(str(spec.get("formula") or "")),
                        "description": _sv(str(spec.get("definition") or "")),
                        "source": _sv(str(spec.get("source") or "")),
                    },
                }
            }
        )
    instruction = str(policy.get("retrieval_instruction") or "")
    if instruction:
        ops.append(
            {
                "put": {
                    "entity": {"nodeId": "https://ontology.context.aws.dev/retrievalInstruction:default"},
                    "properties": {
                        "nodeType": _sv("AWS::CONTEXT::RETRIEVAL_INSTRUCTION"),
                        "retrievalInstructionId": _sv("default"),
                        "retrievalInstructionText": _sv(instruction),
                    },
                }
            }
        )
    return ops


def ensure_ontology(client, name: str, ttl: str, ontology_id: str = "") -> str:
    if ontology_id:
        try:
            client.update_ontology(ontologyId=ontology_id, source=ttl, sourceFormat="TURTLE")
            return ontology_id
        except Exception:
            pass
    created = client.create_ontology(
        name=name,
        description="AgenticWorkbook V1 ontology.",
        source=ttl,
        sourceFormat="TURTLE",
    )
    return created["id"]


def ensure_connection(client, name: str, account: str, aws_region: str, database: str, ingestion_role: str, data_role: str, connection_id: str = "") -> str:
    if connection_id:
        return connection_id
    args = {
        "name": name,
        "dataSource": {
            "type": "GLUE_DATA_CATALOG",
            "location": {"arn": f"arn:aws:glue:{aws_region}:{account}:catalog"},
        },
        "scope": {"selectors": [{"path": [{"level": "glueDatabase", "id": database}]}]},
        "ingestionConfig": {"roleArn": ingestion_role},
    }
    if data_role and "<" not in data_role:
        args["accessConfig"] = {"iamRole": {"roleArn": data_role}}
    created = client.create_connection(**args)
    return created.get("id") or created.get("connectionId")


def ensure_agent_context(client, name: str, connection_id: str, aws_region: str, agent_id: str = "") -> str:
    if agent_id:
        return agent_id
    created = client.create_agent_context(
        name=name,
        description="AgenticWorkbook V1 trial context.",
        connectionMappings=[
            {
                "connectionId": connection_id,
                "ontologyMappings": [{"ontologyId": f"arn:aws:context:{aws_region}::ontology/data"}],
            }
        ],
    )
    agent_id = created["id"]
    status = _wait_active(client, agent_id)
    if status != "ACTIVE":
        raise SystemExit("Agent context did not become ACTIVE in time.")
    return agent_id


def publish_graph(client, agent_id: str, ontology_id: str, policy: dict, account: str, aws_region: str, database: str) -> None:
    try:
        task = client.start_task(
            agentContextId=agent_id,
            description="Import V1 ontology",
            inputConfiguration={"importOntology": {"ontologies": [{"ontologyId": ontology_id}]}},
        )
        _wait_task(client, agent_id, task["taskId"])
    except Exception as error:
        print(f"ontology import warning: {type(error).__name__}")
    queries = verified_queries(policy, account, aws_region, database)
    task = client.start_task(
        agentContextId=agent_id,
        description="Import V1 verified query templates",
        inputConfiguration={
            "importVerifiedQueries": {
                "documents": [
                    {
                        "name": "v1_templates.json",
                        "contentType": "JSON",
                        "content": json.dumps(queries).encode("utf-8"),
                    }
                ]
            }
        },
    )
    status = _wait_task(client, agent_id, task["taskId"])
    if status != "SUCCEEDED":
        raise SystemExit(f"Verified query import status {status or 'unknown'}")
    client.create_change_set(agentContextId=agent_id, operations=metric_operations(policy))


def setup(client, args) -> dict:
    aws_region = args.region
    account = args.account
    database = args.database
    policy = load_policy(Path(args.policy))
    ttl = Path(args.ontology).read_text(encoding="utf-8")
    ontology_id = ensure_ontology(client, args.ontology_name, ttl, args.ontology_id)
    connection_id = ensure_connection(
        client,
        args.connection_name,
        account,
        aws_region,
        database,
        args.ingestion_role,
        args.data_role,
        args.connection_id,
    )
    agent_id = ensure_agent_context(client, args.context_name, connection_id, aws_region, args.agent_context_id)
    publish_graph(client, agent_id, ontology_id, policy, account, aws_region, database)
    return {
        "ONTOLOGY_ID": ontology_id,
        "CONNECTION_ID": connection_id,
        "AGENT_CONTEXT_ID": agent_id,
    }


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Create or update the V1 AWS Context graph.")
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    parser.add_argument("--account", default=os.environ.get("AWS_ACCOUNT_ID", ""))
    parser.add_argument("--database", default=os.environ.get("GLUE_DATABASE", "merchandising"))
    parser.add_argument("--ingestion-role", default=os.environ.get("INGESTION_ROLE_ARN", ""))
    parser.add_argument("--data-role", default=os.environ.get("DATA_ACCESS_ROLE_ARN", ""))
    parser.add_argument("--ontology-id", default=os.environ.get("ONTOLOGY_ID", ""))
    parser.add_argument("--connection-id", default=os.environ.get("CONNECTION_ID", ""))
    parser.add_argument("--agent-context-id", default=os.environ.get("AGENT_CONTEXT_ID", ""))
    parser.add_argument("--ontology-name", default=os.environ.get("ONTOLOGY_NAME", "agenticworkbook-v1-ontology"))
    parser.add_argument("--connection-name", default=os.environ.get("CONNECTION_NAME", "agenticworkbook-v1-glue"))
    parser.add_argument("--context-name", default=os.environ.get("CONTEXT_NAME", "agenticworkbook-v1-context"))
    parser.add_argument("--policy", default=os.environ.get("POLICY_PATH", str(DEFAULT_POLICY)))
    parser.add_argument("--ontology", default=os.environ.get("ONTOLOGY_PATH", str(DEFAULT_ONTOLOGY)))
    parser.add_argument("--dry-run", action="store_true", help="Print planned names and exit without calling AWS.")
    return parser.parse_args(argv)


def main(argv=None) -> None:
    args = parse_args(argv)
    if args.dry_run:
        policy = load_policy(Path(args.policy))
        print(json.dumps({"templates": list((policy.get("templates") or {}).keys()), "metrics": list((policy.get("metrics") or {}).keys())}, indent=2))
        return
    if not args.account:
        args.account = account_id()
    if not args.ingestion_role:
        args.ingestion_role = real_env("INGESTION_ROLE_ARN")
    import boto3

    client = boto3.client("context", region_name=args.region or region())
    ids = setup(client, args)
    for key, value in ids.items():
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
