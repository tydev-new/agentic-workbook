"""Create the merchandising ontology, Glue connection, and Agent Context.

Bring your own ontology: CreateOntology publishes the Turtle document when
AWS Context accepts it. Glue Data Catalog mappings use the AWS managed Data
ontology. A customer ontology cannot be the mapping target for that source.
"""

from __future__ import annotations

import os
import time

import boto3

from common import ROOT, account_id, real_env, region


def main() -> None:
    aws_region = region()
    account = account_id()
    database = os.environ.get("GLUE_DATABASE", "merchandising").strip() or "merchandising"
    ingestion_role = real_env("INGESTION_ROLE_ARN")
    data_role = os.environ.get("DATA_ACCESS_ROLE_ARN", "").strip()
    ttl = (ROOT / "context" / "ontology" / "merchandising.ttl").read_text(encoding="utf-8")
    client = boto3.client("context", region_name=aws_region)
    ontology = client.create_ontology(
        name="Merchandising",
        description="Produce merchandising concepts for AgenticWorkbook.",
        source=ttl,
        sourceFormat="TURTLE",
    )
    print(f"ONTOLOGY_ID={ontology['id']}")
    print(f"ONTOLOGY_VERSION={ontology.get('version', '')}")
    for issue in ontology.get("validationIssues") or []:
        print(f"ontology warning: {issue}")

    connection_args = {
        "name": "merchandising-glue",
        "dataSource": {
            "type": "GLUE_DATA_CATALOG",
            "location": {"arn": f"arn:aws:glue:{aws_region}:{account}:catalog"},
        },
        "scope": {"selectors": [{"path": [{"level": "glueDatabase", "id": database}]}]},
        "ingestionConfig": {"roleArn": ingestion_role},
    }
    if data_role and "<" not in data_role:
        connection_args["accessConfig"] = {"iamRole": {"roleArn": data_role}}
    connection = client.create_connection(**connection_args)
    connection_id = connection.get("id") or connection.get("connectionId")
    print(f"CONNECTION_ID={connection_id}")

    agent = client.create_agent_context(
        name="Merchandising",
        description="Governed produce analytics for AgenticWorkbook.",
        connectionMappings=[
            {
                "connectionId": connection_id,
                "ontologyMappings": [
                    {"ontologyId": f"arn:aws:context:{aws_region}::ontology/data"}
                ],
            }
        ],
    )
    agent_id = agent["id"]
    deadline = time.time() + 180
    status = agent.get("status", "")
    while status not in {"ACTIVE", "FAILED"} and time.time() < deadline:
        time.sleep(5)
        current = client.get_agent_context(agentContextId=agent_id)
        status = current.get("status", "")
    print(f"AGENT_CONTEXT_ID={agent_id}")
    print(f"AGENT_CONTEXT_STATUS={status}")
    if status != "ACTIVE":
        raise SystemExit("Agent context did not become ACTIVE in time.")


if __name__ == "__main__":
    main()
