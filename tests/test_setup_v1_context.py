"""Offline setup checks. No AWS calls."""

from __future__ import annotations

from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from context_api import ContextApiGuard, check_context_call
from scripts import setup_v1_context
from scripts.setup_v1_context import load_policy, publish_graph, task_id_of, verify_published, wait_for_query

ROOT = Path(__file__).resolve().parents[1]
POLICY = load_policy(ROOT / "context" / "v1" / "policy.json")


@pytest.fixture(autouse=True)
def skip_publish_retry_delay(monkeypatch):
    # Preserve publish retries without waiting in real time.
    monkeypatch.setattr(
        setup_v1_context,
        "time",
        SimpleNamespace(time=time.time, sleep=lambda seconds: None),
    )


class SetupStub(ContextApiGuard):
    def __init__(self, drop_template="", fail_query_times=0):
        self.drop_template = drop_template
        self.fail_query_times = fail_query_times
        self.templates = []
        self.metrics = []
        self.instruction = ""
        self.foreign_instruction = ""
        self.tasks = 0
        self.queries = 0

    def start_task(self, **kwargs):
        check_context_call("start_task", kwargs)
        self.tasks += 1
        config = kwargs.get("inputConfiguration") or {}
        if "importVerifiedQueries" in config:
            docs = config["importVerifiedQueries"]["documents"]
            blob = docs[0]["content"].decode("utf-8")
            matched = [template_id for template_id in POLICY["templates"] if template_id in blob and template_id != self.drop_template]
            if matched:
                self.templates.append(max(matched, key=len))
        return {"id": f"task-{self.tasks}"}

    def get_task(self, **kwargs):
        check_context_call("get_task", kwargs)
        return {"status": "COMPLETED"}

    def create_change_set(self, **kwargs):
        check_context_call("create_change_set", kwargs)
        for op in kwargs.get("operations") or []:
            props = ((op.get("put") or op.get("update") or {}).get("properties") or {})
            metric = ((props.get("metricId") or {}).get("stringValue"))
            if metric:
                self.metrics.append(metric)
            text = (props.get("retrievalInstructionText") or {}).get("stringValue")
            if text:
                self.instruction = text
        return {"status": "SUCCEEDED"}

    def search_agent_context(self, **kwargs):
        check_context_call("search_agent_context", kwargs)
        node = (((kwargs.get("filter") or {}).get("equalTo") or {}).get("value") or {}).get("stringValue")
        items = []
        if node == "AWS::CONTEXT::METRIC":
            items = [{"metric": item} for item in self.metrics]
        elif node == "AWS::CONTEXT::VALID_SQL":
            items = [{"template": item} for item in self.templates]
        elif node == "AWS::CONTEXT::RETRIEVAL_INSTRUCTION" and (self.instruction or self.foreign_instruction):
            items = [{"instruction": self.instruction or self.foreign_instruction}]
        return {"items": items}

    def execute_sql(self, **kwargs):
        check_context_call("execute_sql", kwargs)
        self.queries += 1
        if self.queries <= self.fail_query_times:
            raise RuntimeError("No authorized DataAccessRole is configured")
        return {"columnMetadata": [], "rows": []}


def test_task_id_accepts_id_or_task_id():
    assert task_id_of({"id": "abc"}) == "abc"
    assert task_id_of({"taskId": "xyz"}) == "xyz"


def test_publish_imports_every_template_and_verifies_search():
    stub = SetupStub()
    publish_graph(stub, "agent", "ontology", POLICY, "acct", "region", "db")
    assert set(stub.templates) == set(POLICY["templates"])
    assert set(stub.metrics) == set(POLICY["metrics"])
    verify_published(stub, "agent", POLICY)


def test_missing_template_fails_clearly():
    stub = SetupStub(drop_template="gross_margin_percent")
    try:
        publish_graph(stub, "agent", "ontology", POLICY, "acct", "region", "db")
    except SystemExit as error:
        assert "gross_margin_percent" in str(error)
    else:
        raise AssertionError("setup should fail when a template is missing")


def test_query_probe_retries_until_ready(monkeypatch):
    monkeypatch.setattr("scripts.setup_v1_context.lookup_account_id", lambda: "offline-probe")
    stub = SetupStub(fail_query_times=1)
    wait_for_query(stub, "agent", "connection", POLICY, seconds=20, delay=0)
    assert stub.queries >= 2


def test_second_publish_does_not_duplicate_query_templates():
    stub = SetupStub()
    publish_graph(stub, "agent", "ontology", POLICY, "acct", "region", "db")
    first = list(stub.templates)
    publish_graph(stub, "agent", "ontology", POLICY, "acct", "region", "db")
    assert stub.templates == first
    assert len(stub.templates) == len(POLICY["templates"])
