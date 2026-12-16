"""CloudFormation custom resource for AWS Context.

CloudFormation has no AWS Context resource types yet. This function creates
the same ontology, Glue connection, and agent context as
scripts/setup_context.py, returns their ids to the stack, and deletes them
when the stack is deleted. The release bundle ships it with a current boto3.
"""

from __future__ import annotations

import json
import os
import time
import urllib.request
from pathlib import Path

import boto3

HERE = Path(__file__).resolve().parent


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


def _wait_active(client, agent_id: str, seconds: int = 600) -> str:
    deadline = time.time() + seconds
    status = ""
    while time.time() < deadline:
        status = client.get_agent_context(agentContextId=agent_id).get("status", "")
        if status in {"ACTIVE", "FAILED"}:
            return status
        time.sleep(10)
    return status


def create(props: dict) -> tuple[str, dict]:
    region = os.environ["AWS_REGION"]
    account = boto3.client("sts").get_caller_identity()["Account"]
    prefix = props["NamePrefix"]
    client = boto3.client("context", region_name=region)
    ttl = (HERE / "merchandising.ttl").read_text(encoding="utf-8")
    created = ["", "", ""]
    try:
        return _create(client, region, account, prefix, props, ttl, created)
    except Exception:
        delete("|".join(created))
        raise


def _create(client, region: str, account: str, prefix: str, props: dict, ttl: str, created: list) -> tuple[str, dict]:
    ontology = client.create_ontology(
        name=_name(prefix, "ontology"),
        description="Produce merchandising concepts for AgenticWorkbook.",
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
        description="Governed produce analytics for AgenticWorkbook.",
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
            agent_id, connection_id, _ = physical_id.split("|")
            data = {"AgentContextId": agent_id, "ConnectionId": connection_id}
        else:
            delete(physical_id)
            data = {}
        _send(event, context, "SUCCESS", data, physical_id)
    except Exception as error:
        message = f"{type(error).__name__}: {error}"
        print(message)
        _send(event, context, "FAILED", {}, physical_id, reason=message[-250:])
