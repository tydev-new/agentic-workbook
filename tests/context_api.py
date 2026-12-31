"""Reject fake AWS Context calls that the botocore service model does not allow."""

from __future__ import annotations

import botocore.session

_MODEL = botocore.session.get_session().get_service_model("context")
_OPERATIONS = {name: _MODEL.operation_model(name) for name in _MODEL.operation_names}


def _snake(name: str) -> str:
    out = []
    for index, char in enumerate(name):
        if char.isupper() and index:
            out.append("_")
        out.append(char.lower())
    return "".join(out)


_BY_METHOD = {_snake(name): name for name in _OPERATIONS}


def check_context_call(method: str, params: dict) -> None:
    operation = _BY_METHOD.get(method)
    if not operation:
        raise AssertionError(f"context client has no operation {method}")
    shape = _OPERATIONS[operation].input_shape
    allowed = set(shape.members) if shape is not None else set()
    unknown = sorted(set(params) - allowed)
    if unknown:
        raise AssertionError(f"{method} does not accept {', '.join(unknown)}")
    required = set(shape.required_members or []) if shape is not None else set()
    missing = sorted(required - set(params))
    if missing:
        raise AssertionError(f"{method} is missing {', '.join(missing)}")


def check_engine_execute(statement: str, tables: list) -> None:
    check_context_call(
        "execute_sql",
        {
            "agentContextId": "agent",
            "connectionId": "connection",
            "query": {"sql": {"statement": statement, "tables": [{"glueTableArn": name} for name in tables]}},
        },
    )


def check_engine_search(query: str, node_type: str, max_results: int = 20) -> None:
    check_context_call(
        "search_agent_context",
        {
            "agentContextId": "agent",
            "query": query,
            "searchType": "AUTO",
            "maxResults": max_results,
            "filter": {"equalTo": {"key": "nodeType", "value": {"stringValue": node_type}}},
        },
    )


def check_engine_retrieve(messages: list) -> None:
    check_context_call(
        "agentic_retrieve_stream",
        {"agentContextId": "agent", "messages": messages, "analysisConfiguration": {"emitTrace": "DISABLED"}},
    )


class ContextApiGuard:
    """Validate boto style calls, and reject operations the client does not have."""

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def _missing(**kwargs):
            check_context_call(name, kwargs)
            raise AssertionError(f"fake context client does not implement {name}")

        return _missing
