"""CloudFormation custom resource for AWS Context.

CloudFormation has no AWS Context resource types yet. This function creates
the ontology, Glue connection, and agent context, publishes V1 metric
definitions and verified queries, returns their ids to the stack, and
deletes them when the stack is deleted. The release bundle ships it with a
current boto3.
"""

from __future__ import annotations

import json
import os
import time
import urllib.request
from pathlib import Path

import boto3

HERE = Path(__file__).resolve().parent

try:
    from v1_instruction import INSTRUCTION_MARK, build_retrieval_instruction
    from v1_ontology import ontology_problem, reuse_ontology
except ImportError:
    from agent.v1_instruction import INSTRUCTION_MARK, build_retrieval_instruction
    from agent.v1_ontology import ontology_problem, reuse_ontology


def _send(event: dict, context, status: str, data: dict, physical_id: str, reason: str = "") -> None:
    body = json.dumps(
        {
            "Status": status,
            "Reason": reason or f"See CloudWatch log stream {context.log_stream_name}",
            "PhysicalResourceId": physical_id,
            "StackId": event["StackId"],
            "RequestId": event["RequestId"],
            "LogicalResourceId": event["LogicalResourceId"],
            "NoEcho": True,
            "Data": data,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        event["ResponseURL"], data=body, method="PUT", headers={"Content-Type": ""}
    )
    urllib.request.urlopen(request, timeout=30)


def _name(prefix: str, kind: str) -> str:
    """AWS Context names allow letters, digits, and hyphens."""
    return prefix.replace("_", "-") + "-merchandising-" + kind


def _sv(value: str) -> dict:
    return {"stringValue": value}


def _wait_active(client, agent_id: str, seconds: int = 600) -> str:
    deadline = time.time() + seconds
    status = ""
    while time.time() < deadline:
        status = client.get_agent_context(agentContextId=agent_id).get("status", "")
        if status in {"ACTIVE", "FAILED"}:
            return status
        time.sleep(10)
    return status


def _task_id(task: dict) -> str:
    return str((task or {}).get("taskId") or (task or {}).get("id") or "")


def _wait_task(client, agent_id: str, task_id: str, seconds: int = 300) -> str:
    if not task_id:
        raise RuntimeError("AWS Context StartTask returned no task id")
    deadline = time.time() + seconds
    status = ""
    while time.time() < deadline:
        status = client.get_task(agentContextId=agent_id, taskId=task_id).get("status", "")
        if status in {"SUCCEEDED", "COMPLETED", "FAILED", "CANCELLED"}:
            return status
        time.sleep(5)
    return status


def _policy() -> dict:
    path = HERE / "policy.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _bind(sql: str, account: str, region: str, database: str) -> str:
    return (
        (sql or "")
        .replace("<ACCOUNT_ID>", account)
        .replace("<REGION>", region)
        .replace("<GLUE_DATABASE>", database)
    )


def _search_blob(client, agent_id: str, query: str, node_type: str) -> str:
    response = client.search_agent_context(
        agentContextId=agent_id,
        query=query,
        searchType="AUTO",
        maxResults=20,
        filter={"equalTo": {"key": "nodeType", "value": {"stringValue": node_type}}},
    )
    return json.dumps(response.get("items") or [], default=str).lower()


def _verify_published(client, agent_id: str, policy: dict) -> None:
    missing = []
    metric_blob = _search_blob(client, agent_id, "metric", "AWS::CONTEXT::METRIC")
    for metric_id in policy.get("metrics") or {}:
        if metric_id.lower() not in metric_blob:
            missing.append("metric:" + metric_id)
    query_blob = _search_blob(client, agent_id, "verified query template", "AWS::CONTEXT::VALID_SQL")
    for template_id in policy.get("templates") or {}:
        if template_id.lower() not in query_blob:
            missing.append("template:" + template_id)
    instruction_blob = _search_blob(client, agent_id, "retrieval instruction", "AWS::CONTEXT::RETRIEVAL_INSTRUCTION")
    if INSTRUCTION_MARK.lower() not in instruction_blob and "reading" not in instruction_blob:
        missing.append("retrieval_instruction")
    if missing:
        raise RuntimeError("incomplete graph: " + ", ".join(missing))


def publish_v1(client, agent_id: str, ontology_id: str, account: str, region: str, database: str, connection_id: str = "") -> None:
    policy = _policy()
    if not policy:
        return
    task = client.start_task(
        agentContextId=agent_id,
        description="Import V1 ontology",
        inputConfiguration={"importOntology": {"ontologies": [{"ontologyId": ontology_id}]}},
    )
    status = _wait_task(client, agent_id, _task_id(task))
    if status not in {"SUCCEEDED", "COMPLETED"}:
        raise RuntimeError(f"ontology import status {status or 'unknown'}")
    queries = []
    for template_id, spec in (policy.get("templates") or {}).items():
        queries.append(
            {
                "question": spec.get("question") or f"Template for official {template_id}",
                "sql": _bind(str(spec.get("sql") or ""), account, region, database),
            }
        )
    for index, query in enumerate(queries):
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
        status = _wait_task(client, agent_id, _task_id(task))
        if status not in {"SUCCEEDED", "COMPLETED"}:
            raise RuntimeError(f"verified query import status {status or 'unknown'}")
    def _existing(node_type):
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
            metric = (((item.get("properties") or {}).get("metricId") or {}).get("stringValue")) or ""
            if node_id:
                found[metric or node_id] = node_id
        return found

    existing_metrics = _existing("AWS::CONTEXT::METRIC")
    existing_instruction = next(iter(_existing("AWS::CONTEXT::RETRIEVAL_INSTRUCTION").values()), "")
    ops = []
    for metric_id, spec in (policy.get("metrics") or {}).items():
        node_id = existing_metrics.get(metric_id) or f"metric:{metric_id}"
        kind = "update" if metric_id in existing_metrics else "put"
        ops.append(
            {
                kind: {
                    "entity": {"nodeId": node_id},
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
    try:
        current = _search_blob(client, agent_id, "retrieval instruction", "AWS::CONTEXT::RETRIEVAL_INSTRUCTION")
    except Exception:
        current = ""
    if current and current not in {"[]", ""} and INSTRUCTION_MARK.lower() not in current and "items_included" not in current:
        raise RuntimeError("agent context already has a retrieval instruction this setup did not write")
    ontology_text = ""
    ttl_path = HERE / "v1_ontology.ttl"
    if ttl_path.is_file():
        ontology_text = ttl_path.read_text(encoding="utf-8")
    instruction = build_retrieval_instruction(policy, ontology_text)
    if instruction:
        node_id = existing_instruction or "https://ontology.context.aws.dev/retrievalInstruction:default"
        kind = "update" if existing_instruction else "put"
        ops.append(
            {
                kind: {
                    "entity": {"nodeId": node_id},
                    "properties": {
                        "nodeType": _sv("AWS::CONTEXT::RETRIEVAL_INSTRUCTION"),
                        "retrievalInstructionId": _sv("default"),
                        "retrievalInstructionText": _sv(instruction),
                    },
                }
            }
        )
    if ops:
        client.create_change_set(agentContextId=agent_id, operations=ops)
    _verify_published(client, agent_id, policy)
    if connection_id:
        recon = policy.get("reconciliation") or {}
        sql = str(recon.get("sql") or "SELECT 1").replace("<SUBJECT_IDS>", "'setup-probe'")
        sql = _bind(sql, account, region, database)
        deadline = time.time() + 300
        last_error = ""
        ready = False
        while time.time() < deadline:
            try:
                client.execute_sql(
                    agentContextId=agent_id,
                    connectionId=connection_id,
                    query={"sql": {"statement": sql}},
                )
                ready = True
                break
            except Exception as error:
                last_error = str(error)
                time.sleep(10)
        if not ready:
            raise RuntimeError(f"setup query is not ready: {last_error or 'timeout'}")


def create(props: dict) -> tuple[str, dict]:
    region = os.environ["AWS_REGION"]
    account = boto3.client("sts").get_caller_identity()["Account"]
    prefix = props["NamePrefix"]
    client = boto3.client("context", region_name=region)
    ttl_path = HERE / "v1_ontology.ttl"
    if not ttl_path.is_file():
        ttl_path = HERE / "merchandising.ttl"
    ttl = ttl_path.read_text(encoding="utf-8")
    created = ["", "", ""]
    try:
        return _create(client, region, account, prefix, props, ttl, created)
    except Exception:
        delete("|".join(created))
        raise


def _create(client, region: str, account: str, prefix: str, props: dict, ttl: str, created: list) -> tuple[str, dict]:
    ontology = client.create_ontology(
        name=_name(prefix, "ontology"),
        description="AgenticWorkbook V1 ontology.",
        source=ttl,
        sourceFormat="TURTLE",
    )
    created[2] = ontology["id"]
    connection = client.create_connection(
        name=_name(prefix, "glue"),
        dataSource={
            "type": "GLUE_DATA_CATALOG",
            "location": {"arn": f"arn:aws:glue:{region}:{account}:catalog"},
        },
        scope={"selectors": [{"path": [{"level": "glueDatabase", "id": props["GlueDatabase"]}]}]},
        ingestionConfig={"roleArn": props["IngestionRoleArn"]},
    )
    connection_id = connection.get("id") or connection.get("connectionId")
    created[1] = connection_id
    agent = client.create_agent_context(
        name=_name(prefix, "context"),
        description="AgenticWorkbook V1 trial context.",
        connectionMappings=[
            {
                "connectionId": connection_id,
                "ontologyMappings": [{"ontologyId": f"arn:aws:context:{region}::ontology/data"}],
            }
        ],
    )
    agent_id = agent["id"]
    created[0] = agent_id
    physical_id = "|".join([agent_id, connection_id, ontology["id"]])
    status = _wait_active(client, agent_id)
    if status != "ACTIVE":
        raise RuntimeError(f"agent context status {status or 'unknown'}")
    publish_v1(client, agent_id, ontology["id"], account, region, props["GlueDatabase"], connection_id)
    return physical_id, {"AgentContextId": agent_id, "ConnectionId": connection_id}


def delete(physical_id: str) -> None:
    parts = physical_id.split("|")
    if len(parts) != 3:
        return
    agent_id, connection_id, ontology_id = parts
    client = boto3.client("context", region_name=os.environ["AWS_REGION"])
    for call, kwargs in (
        (client.delete_agent_context, {"agentContextId": agent_id}),
        (client.delete_connection, {"connectionId": connection_id}),
        (client.delete_ontology, {"ontologyId": ontology_id}),
    ):
        if not next(iter(kwargs.values())):
            continue
        try:
            call(**kwargs)
        except client.exceptions.ResourceNotFoundException:
            pass
        except Exception as error:  # keep deleting the rest
            print(f"delete warning: {type(error).__name__}")
        time.sleep(5)


def handler(event, context):
    physical_id = event.get("PhysicalResourceId", "none")
    try:
        kind = event["RequestType"]
        if kind == "Create":
            physical_id, data = create(event["ResourceProperties"])
        elif kind == "Update":
            agent_id, connection_id, ontology_id = physical_id.split("|")
            region = os.environ["AWS_REGION"]
            account = boto3.client("sts").get_caller_identity()["Account"]
            client = boto3.client("context", region_name=region)
            props = event["ResourceProperties"]
            ttl_path = HERE / "v1_ontology.ttl"
            ttl = ttl_path.read_text(encoding="utf-8") if ttl_path.is_file() else ""
            policy = _policy()
            if ttl:
                info = client.get_ontology(ontologyId=ontology_id, sourceFormat="TURTLE")
                problem = ontology_problem(info, ttl, policy)
                if problem:
                    created = client.create_ontology(
                        name=info.get("name") or "agenticworkbook-v1-ontology",
                        description="AgenticWorkbook V1 ontology.",
                        source=ttl,
                        sourceFormat="TURTLE",
                    )
                    new_id = created["id"]
                    current = client.get_agent_context(agentContextId=agent_id)
                    mappings = current.get("connectionMappings") or [
                        {"connectionId": connection_id, "ontologyMappings": [{"ontologyId": new_id}]}
                    ]
                    for mapping in mappings:
                        mapping["ontologyMappings"] = [{"ontologyId": new_id}]
                    client.update_agent_context(agentContextId=agent_id, connectionMappings=mappings)
                    publish_v1(client, agent_id, new_id, account, region, props["GlueDatabase"], connection_id)
                    try:
                        client.delete_ontology(ontologyId=ontology_id)
                    except Exception as error:
                        print(f"old ontology delete warning: {type(error).__name__}")
                    physical_id = "|".join([agent_id, connection_id, new_id])
                    data = {"AgentContextId": agent_id, "ConnectionId": connection_id}
                    _send(event, context, "SUCCESS", data, physical_id)
                    return
                reuse_ontology(client, ontology_id, ttl, policy)
            publish_v1(client, agent_id, ontology_id, account, region, props["GlueDatabase"], connection_id)
            data = {"AgentContextId": agent_id, "ConnectionId": connection_id}
        else:
            delete(physical_id)
            data = {}
        _send(event, context, "SUCCESS", data, physical_id)
    except Exception as error:
        message = f"{type(error).__name__}: {error}"
        print(message)
        _send(event, context, "FAILED", {}, physical_id, reason=message[-250:])
