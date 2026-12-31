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
import re
import os
import time
from pathlib import Path

try:
    from common import ROOT, account_id, real_env, region
except ImportError:
    from scripts.common import ROOT, account_id, real_env, region

import sys

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.v1_instruction import INSTRUCTION_MARK, build_retrieval_instruction
from agent.v1_ontology import reuse_ontology

DEFAULT_POLICY = ROOT / "context" / "v1" / "policy.json"
DEFAULT_ONTOLOGY = ROOT / "context" / "v1" / "ontology.ttl"
_ONTOLOGY_TEXT = ""


def _sv(value: str) -> dict:
    return {"stringValue": value}


def task_id_of(task: dict) -> str:
    """StartTask may return id or taskId."""
    return str((task or {}).get("taskId") or (task or {}).get("id") or "")


def _wait_task(client, agent_id: str, task_id: str, seconds: int = 180) -> str:
    if not task_id:
        raise SystemExit("AWS Context StartTask returned no task id.")
    deadline = time.time() + seconds
    status = ""
    while time.time() < deadline:
        current = client.get_task(agentContextId=agent_id, taskId=task_id)
        status = current.get("status", "")
        if status in {"SUCCEEDED", "COMPLETED", "FAILED", "CANCELLED"}:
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


def _node_ids(client, agent_id: str, node_type: str) -> dict[str, str]:
    response = client.search_agent_context(
        agentContextId=agent_id,
        query=node_type,
        searchType="AUTO",
        maxResults=20,
        filter={"equalTo": {"key": "nodeType", "value": {"stringValue": node_type}}},
    )
    found = {}
    for item in response.get("items") or []:
        node_id = str(item.get("nodeId") or "")
        properties = item.get("properties") or {}
        metric = ((properties.get("metricId") or {}).get("stringValue")) or ""
        key = metric or node_id
        if node_id:
            found[key] = node_id
            found[node_id] = node_id
    return found


def _write_op(node_id: str, properties: dict, exists: bool) -> dict:
    kind = "update" if exists else "put"
    return {kind: {"entity": {"nodeId": node_id}, "properties": properties}}


def metric_operations(policy: dict, existing_metrics: dict | None = None, existing_instruction: str = "") -> list[dict]:
    existing_metrics = existing_metrics or {}
    ops = []
    for metric_id, spec in (policy.get("metrics") or {}).items():
        node_id = existing_metrics.get(metric_id) or existing_metrics.get(f"metric:{metric_id}") or f"metric:{metric_id}"
        ops.append(
            _write_op(
                node_id,
                {
                    "nodeType": _sv("AWS::CONTEXT::METRIC"),
                    "metricId": _sv(metric_id),
                    "name": _sv(metric_id),
                    "formula": _sv(str(spec.get("formula") or "")),
                    "description": _sv(str(spec.get("definition") or "")),
                    "source": _sv(str(spec.get("source") or "")),
                },
                bool(existing_metrics.get(metric_id) or existing_metrics.get(f"metric:{metric_id}")),
            )
        )
    instruction = build_retrieval_instruction(policy, _ONTOLOGY_TEXT)
    if instruction:
        node_id = existing_instruction or "https://ontology.context.aws.dev/retrievalInstruction:default"
        ops.append(
            _write_op(
                node_id,
                {
                    "nodeType": _sv("AWS::CONTEXT::RETRIEVAL_INSTRUCTION"),
                    "retrievalInstructionId": _sv("default"),
                    "retrievalInstructionText": _sv(instruction),
                },
                bool(existing_instruction),
            )
        )
    return ops


def ensure_ontology(client, name: str, ttl: str, ontology_id: str = "", policy: dict | None = None, allow_mismatch: bool = False) -> str:
    if ontology_id:
        return reuse_ontology(client, ontology_id, ttl, policy or {}, allow_mismatch)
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


def _search_text(client, agent_id: str, query: str, node_type: str) -> str:
    response = client.search_agent_context(
        agentContextId=agent_id,
        query=query,
        searchType="AUTO",
        maxResults=20,
        filter={"equalTo": {"key": "nodeType", "value": {"stringValue": node_type}}},
    )
    chunks = []
    for item in response.get("items") or []:
        chunks.append(json.dumps(item, default=str))
    return "\n".join(chunks).lower()


def verify_published(client, agent_id: str, policy: dict) -> None:
    missing = []
    metric_blob = _search_text(client, agent_id, "metric", "AWS::CONTEXT::METRIC")
    for metric_id in (policy.get("metrics") or {}):
        if metric_id.lower() not in metric_blob:
            missing.append(f"metric:{metric_id}")
    query_blob = _search_text(client, agent_id, "verified query template", "AWS::CONTEXT::VALID_SQL")
    for template_id in (policy.get("templates") or {}):
        if template_id.lower() not in query_blob:
            missing.append(f"template:{template_id}")
    instruction_blob = _search_text(client, agent_id, "retrieval instruction", "AWS::CONTEXT::RETRIEVAL_INSTRUCTION")
    if INSTRUCTION_MARK.lower() not in instruction_blob and "reading" not in instruction_blob:
        missing.append("retrieval_instruction")
    if missing:
        raise SystemExit("Setup published an incomplete graph: " + ", ".join(missing))


def lookup_account_id() -> str:
    import boto3

    return boto3.client("sts").get_caller_identity()["Account"]


def wait_for_query(client, agent_id: str, connection_id: str, policy: dict, seconds: int = 300, delay: float = 10, account: str = "") -> None:
    recon = policy.get("reconciliation") or {}
    sql = str(recon.get("sql") or "SELECT 1")
    sql = sql.replace("<SUBJECT_IDS>", "'setup-probe'")
    aws_region = os.environ.get("AWS_REGION", "us-east-1").strip() or "us-east-1"
    account = (account or os.environ.get("AWS_ACCOUNT_ID", "")).strip()
    if not account or account.startswith("<"):
        account = lookup_account_id()
    database = os.environ.get("GLUE_DATABASE", "").strip()
    sql = sql.replace("<REGION>", aws_region).replace("<ACCOUNT_ID>", account)
    if database:
        sql = sql.replace("<GLUE_DATABASE>", database)
    tables = list(recon.get("tables") or [])
    tables = [
        name if str(name).startswith("arn:") else f"arn:aws:glue:{aws_region}:{account}:table/{database}/{name}"
        for name in tables
    ]
    deadline = time.time() + seconds
    last_error = ""
    while time.time() < deadline:
        try:
            client.execute_sql(
                agentContextId=agent_id,
                connectionId=connection_id,
                query={"sql": {"statement": sql, "tables": [{"glueTableArn": name} for name in tables]}},
            )
            return
        except Exception as error:
            last_error = str(error)
            if "No authorized DataAccessRole" in last_error or "DataAccessRole" in last_error:
                time.sleep(delay)
                continue
            time.sleep(min(delay, 5))
    raise SystemExit(f"Setup query is not ready: {last_error or 'timeout'}")


def existing_instruction_text(client, agent_id: str) -> str:
    try:
        return _search_text(client, agent_id, "retrieval instruction", "AWS::CONTEXT::RETRIEVAL_INSTRUCTION")
    except Exception:
        return ""


def guard_instruction(client, agent_id: str, overwrite: bool = False) -> None:
    current = existing_instruction_text(client, agent_id)
    if current and INSTRUCTION_MARK.lower() not in current and not overwrite:
        raise SystemExit("This agent context already has a retrieval instruction that setup did not write. Pass --overwrite-instruction to replace it.")


def publish_graph(client, agent_id: str, ontology_id: str, policy: dict, account: str, aws_region: str, database: str, overwrite_instruction: bool = False) -> None:
    guard_instruction(client, agent_id, overwrite_instruction)
    task = client.start_task(
        agentContextId=agent_id,
        description="Import V1 ontology",
        inputConfiguration={"importOntology": {"ontologies": [{"ontologyId": ontology_id}]}},
    )
    status = _wait_task(client, agent_id, task_id_of(task))
    if status not in {"SUCCEEDED", "COMPLETED"}:
        reason = ""
        try:
            reason = str(client.get_task(agentContextId=agent_id, taskId=task_id_of(task)).get("statusReasonCode") or "")
        except Exception:
            reason = ""
        if not (status == "FAILED" and reason == "ONTOLOGY_ALREADY_IMPORTED"):
            raise SystemExit(f"Ontology import status {status or 'unknown'}")
    queries = verified_queries(policy, account, aws_region, database)
    existing_queries = _search_text(client, agent_id, "verified query template", "AWS::CONTEXT::VALID_SQL")
    template_ids = list((policy.get("templates") or {}).keys())
    for index, query in enumerate(queries):
        marker = str(query.get("question") or "").strip().lower()
        template_id = template_ids[index].lower() if index < len(template_ids) else ""
        id_present = bool(template_id) and re.search(r"(?<![a-z0-9_])" + re.escape(template_id) + r"(?![a-z0-9_])", existing_queries)
        if (marker and marker in existing_queries) or id_present:
            continue
        task = client.start_task(
            agentContextId=agent_id,
            description=f"Import V1 verified query template {index + 1}",
            inputConfiguration={
                "importVerifiedQueries": {
                    "documents": [
                        {
                            "name": f"v1_template_{index + 1}.json",
                            "contentType": "JSON",
                            "content": json.dumps([query]).encode("utf-8"),
                        }
                    ]
                }
            },
        )
        status = _wait_task(client, agent_id, task_id_of(task))
        if status not in {"SUCCEEDED", "COMPLETED"}:
            raise SystemExit(f"Verified query import status {status or 'unknown'}")
    existing_metrics = _node_ids(client, agent_id, "AWS::CONTEXT::METRIC")
    instruction_nodes = _node_ids(client, agent_id, "AWS::CONTEXT::RETRIEVAL_INSTRUCTION")
    existing_instruction = next(iter(instruction_nodes.values()), "")
    client.create_change_set(
        agentContextId=agent_id,
        operations=metric_operations(policy, existing_metrics, existing_instruction),
    )
    for attempt in range(12):
        try:
            verify_published(client, agent_id, policy)
            break
        except SystemExit:
            if attempt == 11:
                raise
            time.sleep(5)


def setup(client, args) -> dict:
    aws_region = args.region
    account = args.account
    database = args.database
    policy = load_policy(Path(args.policy))
    global _ONTOLOGY_TEXT
    ttl = Path(args.ontology).read_text(encoding="utf-8")
    _ONTOLOGY_TEXT = ttl
    ontology_id = ensure_ontology(
        client,
        args.ontology_name,
        ttl,
        args.ontology_id,
        policy,
        bool(getattr(args, "allow_ontology_mismatch", False)),
    )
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
    publish_graph(
        client,
        agent_id,
        ontology_id,
        policy,
        account,
        aws_region,
        database,
        overwrite_instruction=bool(getattr(args, "overwrite_instruction", False)),
    )
    wait_for_query(client, agent_id, connection_id, policy, account=account)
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
    parser.add_argument("--overwrite-instruction", action="store_true", help="Replace a retrieval instruction that this setup did not write.")
    parser.add_argument("--allow-ontology-mismatch", action="store_true", help="Reuse a given ontology even when its definitions differ from the policy.")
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
