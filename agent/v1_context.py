"""AWS Context client for the V1 path.

Live calls use boto3. Tests inject a stub. User identity is not forwarded
to AWS Context. Role checks stay in this runtime.
"""

from __future__ import annotations

import os
import threading
from typing import Any

from agent.context_exec import _cell, _sql_query
from agent.v1_sql import bind_placeholders

# ExecuteSql allows 2 concurrent queries per account.
SQL_SEMAPHORE = threading.Semaphore(2)
_CLIENT = None
_CLIENT_LOCK = threading.Lock()


def set_client(client) -> None:
    """Install a stub or live client. Tests use this to avoid AWS."""
    global _CLIENT
    with _CLIENT_LOCK:
        _CLIENT = client


def get_client():
    with _CLIENT_LOCK:
        if _CLIENT is not None:
            return _CLIENT
    return LiveContextClient()


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value or value.startswith("<"):
        raise RuntimeError(f"Set {name} before the V1 AWS Context path.")
    return value


def _string_prop(properties: dict, *keys: str) -> str:
    for key in keys:
        value = properties.get(key)
        if isinstance(value, dict):
            text = value.get("stringValue")
            if text:
                return str(text)
        elif value:
            return str(value)
    return ""


class LiveContextClient:
    """boto3 AWS Context client. Imported only on the live path."""

    def __init__(self, boto_client=None):
        self._client = boto_client

    def _boto(self):
        if self._client is None:
            import boto3
            from botocore.config import Config

            region = os.environ.get("AWS_REGION", "us-east-1").strip() or "us-east-1"
            self._client = boto3.client("context", region_name=region, config=Config(read_timeout=320))
        return self._client

    def retrieve(self, messages: list[dict]) -> dict:
        client = self._boto()
        response = client.agentic_retrieve_stream(
            agentContextId=_required("AGENT_CONTEXT_ID"),
            messages=messages,
            analysisConfiguration={"emitTrace": "DISABLED"},
        )
        result = None
        for event in response.get("stream") or []:
            if "result" in event:
                result = event["result"]
        return result or {}

    def execute_sql(self, statement: str, tables: list[str]) -> list[dict]:
        client = self._boto()
        region = os.environ.get("AWS_REGION", "us-east-1").strip() or "us-east-1"
        account = _required("AWS_ACCOUNT_ID")
        database = os.environ.get("GLUE_DATABASE", "").strip()
        if not database or database.startswith("<"):
            raise RuntimeError("Set GLUE_DATABASE before the V1 AWS Context path.")
        bound = bind_placeholders(statement, account, region, database)
        bound = bound.replace("<DEMO_BUCKET>", os.environ.get("DEMO_BUCKET", ""))
        arns = [f"arn:aws:glue:{region}:{account}:table/{database}/{name}" for name in tables]
        with SQL_SEMAPHORE:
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

    def search(self, query: str, node_type: str, max_results: int = 20) -> list[dict]:
        client = self._boto()
        response = client.search_agent_context(
            agentContextId=_required("AGENT_CONTEXT_ID"),
            query=query,
            searchType="AUTO",
            maxResults=max_results,
            filter={"equalTo": {"key": "nodeType", "value": {"stringValue": node_type}}},
        )
        items = []
        for item in response.get("items") or []:
            properties = item.get("properties") or {}
            items.append(
                {
                    "nodeId": item.get("nodeId"),
                    "metric_id": _string_prop(properties, "metricId", "name"),
                    "name": _string_prop(properties, "name", "metricId"),
                    "formula": _string_prop(properties, "formula"),
                    "description": _string_prop(properties, "description"),
                    "source": _string_prop(properties, "source"),
                    "question": _string_prop(properties, "question"),
                    "sql": _string_prop(properties, "sql"),
                    "template_id": _string_prop(properties, "templateId", "metricId"),
                    "properties": properties,
                }
            )
        return items


def extract_source_queries(result: dict | None) -> list[dict]:
    queries = []
    for item in (result or {}).get("retrievedContext") or []:
        properties = item.get("properties") or {}
        source = properties.get("sourceQuery")
        sql = ""
        if isinstance(source, dict):
            sql = str(source.get("stringValue") or "")
        elif source:
            sql = str(source)
        if not sql:
            continue
        queries.append({"sql": sql, "rows_text": item.get("summary") or "", "nodeId": item.get("nodeId")})
    return queries


def cited_node_ids(result: dict | None) -> list[str]:
    cited = []
    for citation in (result or {}).get("citations") or []:
        for ref in citation.get("references") or []:
            node_id = ref.get("nodeId")
            if node_id and node_id not in cited:
                cited.append(node_id)
    return cited


def metric_from_citations(result: dict | None, policy: dict) -> tuple[str | None, str | None, str | None]:
    """Return definition, source, and metric id from citations or retrieved nodes."""
    metrics = policy.get("metrics") or {}
    retrieved = {}
    for item in (result or {}).get("retrievedContext") or []:
        node_id = item.get("nodeId")
        if node_id:
            retrieved[node_id] = item
    cited = cited_node_ids(result)
    candidates = cited + [node_id for node_id in retrieved if node_id not in cited]
    for node_id in candidates:
        metric_id = ""
        if str(node_id).startswith("metric:"):
            metric_id = str(node_id).split(":", 1)[1]
        item = retrieved.get(node_id) or {}
        properties = item.get("properties") or {}
        metric_id = metric_id or _string_prop(properties, "metricId", "name")
        if metric_id not in metrics:
            continue
        spec = metrics[metric_id]
        description = _string_prop(properties, "description") or str(spec.get("definition") or "")
        formula = _string_prop(properties, "formula") or str(spec.get("formula") or "")
        source = _string_prop(properties, "source") or str(spec.get("source") or "")
        definition = description
        if formula and formula not in definition:
            definition = (definition + " Formula: " + formula).strip()
        if not source:
            source = "AWS Context metric node (" + metric_id + ")"
        elif node_id in cited:
            source = source + " (cited)"
        return definition, source, metric_id
    return None, None, None


def build_messages(prompt: str, history: list | None) -> list[dict]:
    messages: list[dict[str, Any]] = []
    for turn in history or []:
        if not isinstance(turn, dict):
            continue
        role = str(turn.get("role") or "user").upper()
        if role not in {"USER", "ASSISTANT"}:
            role = "USER"
        content = str(turn.get("content") or "").strip()
        if not content:
            continue
        if not messages and role != "USER":
            continue
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"] += "\n" + content
        else:
            messages.append({"role": role, "content": content})
    if messages and messages[-1]["role"] == "USER":
        messages[-1]["content"] += "\n" + prompt
    else:
        messages.append({"role": "USER", "content": prompt})
    return messages
