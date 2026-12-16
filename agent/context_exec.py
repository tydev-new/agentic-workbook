"""Live AWS Context ExecuteSql path.

Local mode is the default and does not import boto3. Context mode substitutes
the placeholder account and region, then runs one read only statement.
"""

from __future__ import annotations

import os


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value or value.startswith("<"):
        raise RuntimeError(f"Set {name} before EXECUTION_MODE=context.")
    return value


def _cell(value: dict):
    for key in ("stringValue", "longValue", "doubleValue", "booleanValue", "jsonValue"):
        if key in value and value[key] is not None:
            return value[key]
    if value.get("nullValue") is True or "nullValue" in value:
        return None
    return None


def _sql_query(client, statement: str, arns: list[str]) -> dict:
    """Newer boto3 takes tables=[{glueTableArn}]; older boto3 took tableArnList."""
    try:
        shape = client.meta.service_model.operation_model("ExecuteSql").input_shape
        fields = shape.members["query"].members["sql"].members
    except Exception:
        fields = {}
    if "tables" in fields:
        return {"statement": statement, "tables": [{"glueTableArn": arn} for arn in arns]}
    return {"statement": statement, "tableArnList": arns}


def execute_sql(statement: str, tables: list[str]) -> list[dict]:
    import boto3

    region = os.environ.get("AWS_REGION", "us-east-1").strip() or "us-east-1"
    account = _required("AWS_ACCOUNT_ID")
    database = os.environ.get("GLUE_DATABASE", "merchandising").strip() or "merchandising"
    bound = (
        statement.replace("<ACCOUNT_ID>", account)
        .replace("<REGION>", region)
        .replace("<DEMO_BUCKET>", os.environ.get("DEMO_BUCKET", ""))
        .replace(":table/merchandising/", f":table/{database}/")
    )
    arns = [f"arn:aws:glue:{region}:{account}:table/{database}/{name}" for name in tables]
    client = boto3.client("context", region_name=region)
    response = client.execute_sql(
        agentContextId=_required("AGENT_CONTEXT_ID"),
        connectionId=_required("CONNECTION_ID"),
        query={"sql": _sql_query(client, bound, arns)},
    )
    columns = [column["name"] for column in response.get("columnMetadata", [])]
    rows = []
    for row in response.get("rows", []):
        values = [_cell(cell) for cell in row.get("values", [])]
        rows.append(dict(zip(columns, values)))
    return rows
