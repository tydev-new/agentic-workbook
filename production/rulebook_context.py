"""Publish approved metric definitions to AWS Context, and keep the local catalog in sync.

Rulebook intake proposes. Plain code checks. Nothing here runs before the rulebook
owner approves: rulebook_intake.approve() calls publish_metric_definitions() only
after its own checks pass.

What one approved metric definition becomes:
* an AWS::CONTEXT::METRIC node (metricId, name, formula, description, source),
  the same node shape scripts/setup_v1_context.py writes and V1 reads back;
* for a new metric, an AWS::CONTEXT::VALID_SQL verified query built from an
  existing official template (template_from). The query text of that template is
  kept and wrapped so the chosen output column (value_from) is also returned
  under the new metric id. The question names the new metric id, which is how V1
  maps a verified query to a metric;
* for a new metric, the retrieval instruction lists the new metric id under
  "Official metrics", so the reading step can name it;
* the local V1 policy (context/v1/policy.json) and, when present, the shared
  access rulebook (context/shared/access_policy.json) get the new metric, its
  template, and the roles allowed to see it. V1 uses those files for role
  permissions and for the list of metric ids it searches in AWS Context.

Every value written is checked against typed fields and catalog lookups. No
question text is inspected.
"""
from __future__ import annotations

import copy
import hashlib

import rulebook_query as rq
import json
import re
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DEFAULT_POLICY = ROOT / "context" / "v1" / "policy.json"
DEFAULT_ACCESS = ROOT / "context" / "shared" / "access_policy.json"

METRIC_NODE_TYPE = "AWS::CONTEXT::METRIC"
QUERY_NODE_TYPE = "AWS::CONTEXT::VALID_SQL"
INSTRUCTION_NODE_TYPE = "AWS::CONTEXT::RETRIEVAL_INSTRUCTION"
INSTRUCTION_NODE_ID = "https://ontology.context.aws.dev/retrievalInstruction:default"
INSTRUCTION_LIMIT = 2048
OFFICIAL_MARK = "Official metrics: "

_METRIC_ID = re.compile(r"[a-z][a-z0-9_]{1,62}\Z")
_COLUMN = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_TEXT_BAD = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
DEFINITION_KEYS = {"metric_id", "label", "definition", "formula", "formula_expression", "source", "roles"}
REQUIRED_KEYS = ("metric_id", "definition", "source")


def _sv(value) -> dict:
    return {"stringValue": str(value)}


def _text(properties: dict, key: str) -> str:
    value = (properties or {}).get(key)
    if isinstance(value, dict):
        return str(value.get("stringValue") or "")
    return str(value or "")


def _plain(value, name, limit, problems, required=True):
    if value is None or value == "":
        if required:
            problems.append(name + " is required")
        return ""
    if not isinstance(value, str):
        problems.append(name + " must be text")
        return ""
    text = value.strip()
    if required and not text:
        problems.append(name + " is required")
    if len(text) > limit:
        problems.append(name + " is longer than " + str(limit) + " characters")
    if _TEXT_BAD.search(text) or "\n" in text or "\r" in text:
        problems.append(name + " must be one line of plain text")
    return text


DEFAULT_SCHEMA = {
    "daily_sales": {"sale_date": "identifier", "store_id": "identifier", "sku_id": "identifier", "region": "identifier",
                   "units": "measure", "net_sales": "measure", "cogs": "measure", "shrink": "measure", "promo_id": "identifier"},
    "products": {"sku_id": "identifier", "sku_name": "identifier", "unit": "identifier", "base_price": "measure", "unit_cost": "measure"},
    "promotions": {"promo_id": "identifier", "promo_name": "identifier", "sku_id": "identifier", "start_date": "identifier", "end_date": "identifier"},
    "stores": {"store_id": "identifier", "store_name": "identifier", "region": "identifier", "city": "identifier", "opened_on": "identifier"},
    "promo_ledger": {"promo_id": "identifier", "promo_name": "identifier", "sku_id": "identifier", "ledger_net_sales": "measure",
                    "ledger_units": "measure", "as_of_utc": "identifier"},
}


def catalog_schema(access):
    """Known Glue tables and columns, from the shared access rulebook when it exists."""
    if isinstance(access, dict):
        tables = ((access.get("datasets") or {}).get("grocery") or {}).get("tables")
        if isinstance(tables, dict) and tables:
            return tables
    return DEFAULT_SCHEMA


def template_output_columns(sql: str) -> set[str]:
    """Column aliases the outer SELECT of a template returns."""
    return set(re.findall(r'AS\s+"([A-Za-z_][A-Za-z0-9_]*)"', sql or ""))


def split_metric_definitions(proposal):
    """Metric definitions sit beside the rulebook in the proposal wrapper."""
    if isinstance(proposal, dict) and "rulebook" in proposal and "rulebook_id" not in proposal:
        if "metric_definitions" not in proposal:
            return None
        return proposal.get("metric_definitions")
    return None


def check_metric_definitions(definitions, policy: dict, access: dict | None = None):
    """Return (clean list, problems). Empty problems means every definition is safe to publish."""
    problems: list[str] = []
    if definitions is None:
        return [], problems
    if not isinstance(definitions, list):
        return [], ["metric_definitions must be a list"]
    if len(definitions) > 20:
        return [], ["metric_definitions has more than 20 entries"]
    metrics = policy.get("metrics") or {}
    templates = policy.get("templates") or {}
    role_perms = policy.get("role_permissions") or {}
    access_metrics = {}
    if isinstance(access, dict):
        access_metrics = (((access.get("datasets") or {}).get("grocery") or {}).get("officialMetrics") or {})
    clean = []
    seen = set()
    for index, item in enumerate(definitions):
        where = "metric definition " + str(index + 1)
        if not isinstance(item, dict):
            problems.append(where + " must be an object")
            continue
        extra = sorted(set(item).difference(DEFINITION_KEYS))
        if extra:
            problems.append(where + " has unexpected field " + str(extra[0]))
        metric_id = item.get("metric_id")
        if not isinstance(metric_id, str) or not _METRIC_ID.fullmatch(metric_id):
            problems.append(where + " metric_id must be lower case letters, digits, and underscores")
            continue
        where = "metric " + metric_id
        if metric_id in seen:
            problems.append(where + " is listed twice")
        seen.add(metric_id)
        entry = {"metric_id": metric_id}
        entry["definition"] = _plain(item.get("definition"), where + " definition", 600, problems)
        entry["source"] = _plain(item.get("source"), where + " source", 200, problems)
        entry["formula"] = _plain(item.get("formula"), where + " formula", 300, problems, required=False)
        entry["label"] = _plain(item.get("label"), where + " label", 80, problems, required=False)
        existing = metric_id in metrics
        entry["new"] = not existing
        roles = item.get("roles")
        if existing:
            if item.get("template_from") not in (None, "", metric_id):
                problems.append(where + " already exists, so template_from must be empty or its own id")
            if item.get("value_from") not in (None, ""):
                problems.append(where + " already exists, so value_from must be empty")
            if not entry["formula"]:
                entry["formula"] = str(metrics[metric_id].get("formula") or "")
            if not entry["label"]:
                entry["label"] = str(metrics[metric_id].get("label") or metric_id)
            if roles not in (None, []):
                problems.append(where + " already exists, so roles cannot be changed here")
            entry["roles"] = []
        else:
            expression = item.get("formula_expression")
            try:
                _node, measures = rq.parse_formula(expression)
                entry["formula_expression"] = str(expression).strip()
                sql, tables, _m = rq.build_template_sql(metric_id, entry["formula_expression"])
                schema = catalog_schema(access)
                sql_problems = rq.check_template_sql(sql, metric_id, schema, sorted(schema))
                for problem in sql_problems:
                    problems.append(where + " " + problem)
                entry["query_sql"] = sql
                entry["tables"] = tables
                entry["measures"] = sorted(measures)
            except rq.FormulaError as exc:
                problems.append(where + " " + str(exc))
                entry["formula_expression"] = ""
            if not entry["label"]:
                entry["label"] = metric_id.replace("_", " ")
            if not isinstance(roles, list) or not roles or any(not isinstance(r, str) for r in roles):
                problems.append(where + " roles must be a non-empty list of role names")
                roles = []
            for role in roles:
                perms = role_perms.get(role)
                if not isinstance(perms, dict) or not perms.get("official"):
                    problems.append(where + " role " + str(role) + " cannot see official metrics")
            entry["roles"] = list(dict.fromkeys(roles))
        clean.append(entry)
    return clean, problems


def metric_changes(clean: list[dict], policy: dict) -> list[dict]:
    """Definitions that differ from the local catalog."""
    metrics = policy.get("metrics") or {}
    changed = []
    for entry in clean:
        if entry["new"]:
            changed.append(entry)
            continue
        spec = metrics.get(entry["metric_id"]) or {}
        if (str(spec.get("definition") or "") != entry["definition"]
                or str(spec.get("formula") or "") != entry["formula"]
                or str(spec.get("source") or "") != entry["source"]):
            changed.append(entry)
    return changed


def wrap_template_sql(base_sql: str, value_from: str, metric_id: str) -> str:
    inner = (base_sql or "").strip().rstrip(";")
    return ('SELECT published_metric.*, published_metric."' + value_from + '" AS "' + metric_id
            + '" FROM (' + inner + ') AS published_metric')


def template_question(metric_id: str) -> str:
    return ("Template for official " + metric_id + " of any catalog subject. Replace <SUBJECT_ID> with the "
            "subject id, or remove the subject filter to compare several subjects.")


def synced_documents(changed: list[dict], policy: dict, access: dict | None):
    """Return copies of the local policy and access rulebook with the approved definitions."""
    policy = copy.deepcopy(policy)
    access = copy.deepcopy(access) if isinstance(access, dict) else None
    for entry in changed:
        metric_id = entry["metric_id"]
        if not entry["new"]:
            spec = policy["metrics"][metric_id]
            spec["definition"] = entry["definition"]
            spec["formula"] = entry["formula"]
            spec["source"] = entry["source"]
            continue
        base_id = "sales_lift" if "sales_lift" in (policy.get("metrics") or {}) else next(iter(policy.get("metrics") or {"": {}}))
        base = copy.deepcopy((policy.get("metrics") or {}).get(base_id) or {})
        measures = set(entry.get("measures") or [])
        base.update({
            "id": metric_id,
            "label": entry["label"],
            "aliases": [entry["label"]] if entry["label"] != metric_id.replace("_", " ") else [],
            "value_column": metric_id,
            "formula": entry["formula"] or entry.get("formula_expression") or "",
            "definition": entry["definition"],
            "source": entry["source"],
            "required_inputs": ["promo_sales"],
            "coverage": [{"column": "promo_days", "min_from": "subject.length_days"}],
            "reconcile_column": "promo_sales",
        })
        base.pop("positive_inputs", None)
        # The copied spec belongs to another metric. The display kind comes from this
        # metric's own formula: a ratio is a percent, a formula over sales or cost is
        # currency, and a formula over units only is a plain number.
        base["value_kind"] = rq.value_kind(entry.get("formula_expression") or "")
        if "daily_sales.baseline_net_sales" in measures or "daily_sales.baseline_units" in measures:
            base["required_inputs"] = ["promo_sales", "baseline_sales"]
        policy.setdefault("metrics", {})[metric_id] = base
        policy.setdefault("templates", {})[metric_id] = {
            "question": template_question(metric_id),
            "tables": list(entry.get("tables") or []),
            "sql": entry["query_sql"],
        }
        for role in entry["roles"]:
            metrics = policy["role_permissions"][role].setdefault("metrics", [])
            if metric_id not in metrics:
                metrics.append(metric_id)
        if access is not None:
            grocery = access["datasets"]["grocery"]
            official = grocery.setdefault("officialMetrics", {})
            source_columns = sorted(m for m in measures)
            official[metric_id] = {
                "sourceColumns": source_columns,
                "shownInputs": sorted(set(source_columns) | {"daily_sales.net_sales"}),
                "roles": list(entry["roles"]),
            }
            for dim in (grocery.get("breakdownDimensions") or {}).values():
                for key in ("officialFor", "exploratoryFor", "unsupportedFor"):
                    listed = dim.get(key)
                    if isinstance(listed, list) and base_id in listed and metric_id not in listed:
                        listed.append(metric_id)
    return policy, access


def instruction_with_metrics(text: str, metric_ids: list[str]) -> str:
    lines = (text or "").split("\n")
    for index, line in enumerate(lines):
        if OFFICIAL_MARK in line:
            head, rest = line.split(OFFICIAL_MARK, 1)
            listed, dot, tail = rest.partition(".")
            names = [n.strip() for n in listed.split(",") if n.strip() and n.strip() != "none"]
            for metric_id in metric_ids:
                if metric_id not in names:
                    names.append(metric_id)
            lines[index] = head + OFFICIAL_MARK + (", ".join(names) or "none") + dot + tail
            break
    else:
        raise ValueError("retrieval instruction has no Official metrics line")
    return "\n".join(lines)


class ContextStore:
    """AWS Context graph operations used by publish. Tests use MemoryContextStore."""

    def __init__(self, boto_client, agent_context_id: str):
        self.client = boto_client
        self.agent_id = agent_context_id

    def nodes(self, node_type: str, query: str) -> list[dict]:
        found = []
        response = self.client.search_agent_context(
            agentContextId=self.agent_id, query=query, searchType="AUTO", maxResults=50,
            filter={"equalTo": {"key": "nodeType", "value": {"stringValue": node_type}}},
        )
        for item in response.get("items") or []:
            found.append({"nodeId": str(item.get("nodeId") or ""), "properties": item.get("properties") or {}})
        return found

    def metrics(self) -> dict[str, dict]:
        out = {}
        for node in self.nodes(METRIC_NODE_TYPE, "metric"):
            metric_id = _text(node["properties"], "metricId") or _text(node["properties"], "name")
            if metric_id:
                out[metric_id] = node
        return out

    def queries(self) -> list[dict]:
        return self.nodes(QUERY_NODE_TYPE, "verified query template")

    def instruction(self):
        nodes = self.nodes(INSTRUCTION_NODE_TYPE, "retrieval instruction")
        if not nodes:
            return "", ""
        return nodes[0]["nodeId"], _text(nodes[0]["properties"], "retrievalInstructionText")

    def dry_run(self, sql: str, tables: list[str]) -> list[dict]:
        """Execute a bound template through AWS Context ExecuteSql. Read only."""
        import os
        region = os.environ.get("AWS_REGION", "us-east-1").strip() or "us-east-1"
        account = os.environ.get("AWS_ACCOUNT_ID", "").strip()
        database = os.environ.get("GLUE_DATABASE", "").strip()
        connection = os.environ.get("CONNECTION_ID", "").strip()
        if not (account and database and connection):
            raise RuntimeError("Set AWS_ACCOUNT_ID, GLUE_DATABASE, and CONNECTION_ID before the dry run.")
        bound = sql.replace("<ACCOUNT_ID>", account).replace("<REGION>", region).replace("<GLUE_DATABASE>", database)
        arns = [f"arn:aws:glue:{region}:{account}:table/{database}/{name}" for name in tables]
        try:
            fields = self.client.meta.service_model.operation_model("ExecuteSql").input_shape.members["query"].members["sql"].members
        except Exception:
            fields = {"tables": None}
        sql_query = ({"statement": bound, "tables": [{"glueTableArn": arn} for arn in arns]} if "tables" in fields
                     else {"statement": bound, "tableArnList": arns})
        response = self.client.execute_sql(
            agentContextId=self.agent_id,
            connectionId=connection,
            query={"sql": sql_query},
        )
        columns = [column["name"] for column in response.get("columnMetadata", [])]
        rows = []
        for row in response.get("rows", []):
            values = []
            for cell in row.get("values", []):
                if isinstance(cell, dict):
                    value = None
                    for key in ("stringValue", "longValue", "doubleValue", "booleanValue", "jsonValue"):
                        if cell.get(key) is not None:
                            value = cell[key]
                            break
                    values.append(value)
                else:
                    values.append(cell)
            rows.append(dict(zip(columns, values)))
        return rows

    def apply(self, operations: list[dict], seconds: int = 120) -> None:
        if not operations:
            return
        created = self.client.create_change_set(agentContextId=self.agent_id, operations=operations)
        change_id = created.get("id") or created.get("changeSetId")
        status = str(created.get("status") or "")
        deadline = time.time() + seconds
        while status not in {"PUBLISHED", "FAILED", "SUPPRESSED"} and change_id and time.time() < deadline:
            time.sleep(3)
            status = str(self.client.get_change_set(agentContextId=self.agent_id, changeSetId=change_id).get("status") or "")
        if status and status != "PUBLISHED":
            raise RuntimeError("AWS Context change set status " + status)


def _put(node_id: str, properties: dict, exists: bool) -> dict:
    return {"update" if exists else "put": {"entity": {"nodeId": node_id}, "properties": properties}}


def build_operations(changed: list[dict], synced_policy: dict, store: ContextStore):
    """Change set operations for the approved definitions, plus what was there before (for undo)."""
    existing = store.metrics()
    existing_queries = store.queries()
    operations = []
    undo = []
    new_ids = []
    instruction_note = {}
    for entry in changed:
        metric_id = entry["metric_id"]
        node = existing.get(metric_id)
        node_id = node["nodeId"] if node else "metric:" + metric_id
        props = {
            "nodeType": _sv(METRIC_NODE_TYPE),
            "metricId": _sv(metric_id),
            "name": _sv(metric_id),
            "formula": _sv(entry["formula"]),
            "description": _sv(entry["definition"]),
            "source": _sv(entry["source"]),
        }
        operations.append(_put(node_id, props, bool(node)))
        if node:
            undo.append({"update": {"entity": {"nodeId": node_id}, "properties": node["properties"]}})
        else:
            undo.append({"delete": {"entity": {"nodeId": node_id}}})
        if entry["new"]:
            new_ids.append(metric_id)
            template = synced_policy["templates"][metric_id]
            question = template["question"]
            sql = template["sql"]
            question_sha = hashlib.sha256(question.encode("utf-8")).hexdigest()
            sql_sha = hashlib.sha256(sql.encode("utf-8")).hexdigest()
            # AWS Context names verified query nodes by the hashes of their question and SQL,
            # and rejects the node unless both hash properties are present.
            query_node = "validSql:" + question_sha + ":" + sql_sha
            already = any(q["nodeId"] == query_node for q in existing_queries)
            operations.append(_put(query_node, {
                "nodeType": _sv(QUERY_NODE_TYPE),
                "question": _sv(question),
                "sql": _sv(sql),
                "questionSha256": _sv(question_sha),
                "sqlSha256": _sv(sql_sha),
            }, already))
            if not already:
                undo.append({"delete": {"entity": {"nodeId": query_node}}})
    if new_ids:
        node_id, text = store.instruction()
        if text:
            updated = instruction_with_metrics(text, new_ids)
            # The instruction has a 2048 character limit and V1's own instruction nearly
            # fills it. When the new ids do not fit, leave the instruction as it is and
            # report that, instead of failing the publish.
            if updated != text and len(updated) > INSTRUCTION_LIMIT:
                instruction_note["instruction_updated"] = False
                instruction_note["instruction_note"] = (
                    "retrieval instruction left unchanged: adding " + ", ".join(new_ids)
                    + " would make it longer than " + str(INSTRUCTION_LIMIT) + " characters")
                updated = text
            elif updated != text:
                instruction_note["instruction_updated"] = True
            if updated != text:
                operations.append(_put(node_id or INSTRUCTION_NODE_ID, {
                    "nodeType": _sv(INSTRUCTION_NODE_TYPE),
                    "retrievalInstructionId": _sv("default"),
                    "retrievalInstructionText": _sv(updated),
                }, bool(node_id)))
                undo.append({"update": {"entity": {"nodeId": node_id or INSTRUCTION_NODE_ID}, "properties": {
                    "nodeType": _sv(INSTRUCTION_NODE_TYPE),
                    "retrievalInstructionId": _sv("default"),
                    "retrievalInstructionText": _sv(text),
                }}})
    return operations, undo, instruction_note


READBACK_SECONDS = 45


def _readback_missing(store, changed, synced_policy) -> list[str]:
    """Metric ids whose definition, or whose new verified query, is not readable yet."""
    present = store.metrics()
    queries = None
    missing = []
    for entry in changed:
        metric_id = entry["metric_id"]
        node = present.get(metric_id)
        if not node or _text(node["properties"], "description") != entry["definition"]:
            missing.append(metric_id)
            continue
        if entry.get("new"):
            if queries is None:
                queries = store.queries()
            template = (synced_policy.get("templates") or {}).get(metric_id) or {}
            if not any(_text(q["properties"], "question") == template.get("question")
                       and _text(q["properties"], "sql") == template.get("sql") for q in queries):
                missing.append(metric_id)
    return missing


def dry_run_new_templates(changed, synced_policy, store) -> list[dict]:
    """Run each new metric's template for one catalog subject. Nothing is published here."""
    catalog = ((synced_policy.get("subjects") or {}).get("catalog") or [])
    subject_id = str(catalog[0].get("id") or "") if catalog else ""
    results = []
    for entry in changed:
        if not entry.get("new"):
            continue
        metric_id = entry["metric_id"]
        template = (synced_policy.get("templates") or {}).get(metric_id) or {}
        sql = rq.dry_run_sql(str(template.get("sql") or ""), subject_id)
        tables = list(template.get("tables") or [])
        item = {"metric_id": metric_id, "subject_id": subject_id, "ok": False, "rows": 0}
        runner = getattr(store, "dry_run", None)
        if runner is None:
            item["error"] = "no dry run available"
        else:
            try:
                rows = runner(sql, tables)
                item["rows"] = len(rows or [])
                item["ok"] = bool(rows) and all(row.get(metric_id) is not None for row in rows)
                if not item["ok"]:
                    item["error"] = "dry run returned no rows or no metric value"
            except Exception as exc:
                item["error"] = type(exc).__name__
        results.append(item)
    return results


def publish_metric_definitions(changed, policy_path, access_path, store: ContextStore | None, publish_dir) -> dict:
    """Write approved definitions to AWS Context and sync the local catalog. Called only after approval."""
    policy_path = Path(policy_path)
    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    access_path = Path(access_path) if access_path else None
    access = json.loads(access_path.read_text(encoding="utf-8")) if access_path and access_path.is_file() else None
    synced_policy, synced_access = synced_documents(changed, policy, access)
    result = {"context_published": [], "local_synced": []}
    if store is not None:
        dry = dry_run_new_templates(changed, synced_policy, store)
        result["dry_run"] = dry
        failed = [item for item in dry if not item["ok"]]
        if failed:
            raise RuntimeError("dry run failed for " + ", ".join(item["metric_id"] for item in failed))
        operations, undo, instruction_note = build_operations(changed, synced_policy, store)
        result.update(instruction_note)
        try:
            store.apply(operations)
            # Search can lag a published change set by a few seconds. Read back again
            # for a short time before treating the publish as failed and undoing it.
            missing = _readback_missing(store, changed, synced_policy)
            deadline = time.time() + READBACK_SECONDS
            while missing and time.time() < deadline:
                time.sleep(3)
                missing = _readback_missing(store, changed, synced_policy)
            if missing:
                raise RuntimeError("AWS Context read back did not match for " + ", ".join(missing))
            result["context_published"].extend(entry["metric_id"] for entry in changed)
        except Exception:
            try:
                store.apply(list(reversed(undo)))
            except Exception:
                pass
            raise
    policy_path.write_text(json.dumps(synced_policy, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    result["local_synced"].append(str(policy_path))
    if access is not None and synced_access is not None:
        access_path.write_text(json.dumps(synced_access, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
        result["local_synced"].append(str(access_path))
    out = Path(publish_dir)
    out.mkdir(parents=True, exist_ok=True)
    record = out / "metric_definitions_published.json"
    record.write_text(json.dumps({"metric_definitions": changed}, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    result["record"] = str(record)
    return result
