"""Load V1 policy, metric definitions, and verified query templates.

Company vocabulary lives in configuration or AWS Context. The engine reads
those documents and does not hardcode metric names or dataset terms.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_POLICY = ROOT / "context" / "v1" / "policy.json"


def policy_path() -> Path:
    raw = os.environ.get("POLICY_PATH", "").strip()
    if raw:
        return Path(raw)
    return DEFAULT_POLICY


def load_policy(path: Path | None = None) -> dict:
    target = path or policy_path()
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("policy document must be an object")
    return data


def compile_patterns(items: list | None) -> list[dict]:
    compiled = []
    for item in items or []:
        pattern = str(item.get("pattern") or "")
        if not pattern:
            continue
        compiled.append({**item, "regex": re.compile(pattern, re.I)})
    return compiled


def known_roles(policy: dict) -> set[str]:
    roles = {str(item).strip().lower() for item in policy.get("allowed_roles") or []}
    roles.update(str(item).strip().lower() for item in policy.get("known_roles") or [])
    exploratory = ((policy.get("exploratory") or {}).get("roles") or {})
    roles.update(str(item).strip().lower() for item in exploratory)
    return {item for item in roles if item}


def overlay_from_context(policy: dict, metrics: list[dict], queries: list[dict]) -> dict:
    """Prefer metric definitions and templates returned by AWS Context."""
    merged = json.loads(json.dumps(policy))
    metric_map = dict(merged.get("metrics") or {})
    for item in metrics or []:
        metric_id = str(item.get("metric_id") or item.get("metricId") or item.get("name") or "").strip()
        if not metric_id:
            continue
        current = dict(metric_map.get(metric_id) or {"id": metric_id})
        if item.get("description"):
            current["definition"] = item["description"]
        if item.get("formula"):
            current["formula"] = item["formula"]
        if item.get("source"):
            current["source"] = item["source"]
        metric_map[metric_id] = current
    merged["metrics"] = metric_map

    templates = dict(merged.get("templates") or {})
    for item in queries or []:
        sql = str(item.get("sql") or "")
        template_question = str(item.get("question") or "")
        template_id = str(item.get("template_id") or "")
        if not template_id:
            for metric_id in metric_map:
                if metric_id and metric_id in template_question:
                    template_id = metric_id
                    break
        placeholder = str((merged.get("subject_filter") or {}).get("placeholder") or "<SUBJECT_ID>")
        if template_id and sql and placeholder not in sql and placeholder not in template_question:
            continue
        if template_id and sql and placeholder not in sql:
            continue
        if template_id and sql and "arn:aws" not in sql.lower():
            continue
        if template_id and sql:
            current = dict(templates.get(template_id) or {})
            current["sql"] = sql
            if template_question:
                current["question"] = template_question
            templates[template_id] = current
    merged["templates"] = templates
    return merged


def metric_aliases(policy: dict) -> list[tuple[str, re.Pattern]]:
    found = []
    for metric_id, spec in (policy.get("metrics") or {}).items():
        aliases = list(spec.get("aliases") or [])
        aliases.append(metric_id.replace("_", " "))
        aliases.append(metric_id)
        for alias in aliases:
            text = str(alias).strip()
            if not text:
                continue
            found.append((metric_id, re.compile(r"\b" + re.escape(text) + r"\b", re.I)))
    found.sort(key=lambda item: len(item[1].pattern), reverse=True)
    return found


def detect_metrics(text: str, policy: dict) -> list[str]:
    found = []
    matched_spans = []
    blob = text or ""
    for metric_id, regex in metric_aliases(policy):
        match = regex.search(blob)
        if not match:
            continue
        span = match.span()
        if any(span[0] >= other[0] and span[1] <= other[1] for other in matched_spans):
            continue
        if metric_id not in found:
            found.append(metric_id)
            matched_spans.append(span)
    return found


def catalog_by_id(policy: dict) -> dict[str, dict]:
    catalog = {}
    for item in (policy.get("subjects") or {}).get("catalog") or []:
        subject_id = str(item.get("id") or "")
        if subject_id:
            catalog[subject_id] = item
    return catalog


def match_subjects(text: str, policy: dict) -> tuple[list[str], str]:
    """Return catalog subject ids named in text, plus an ambiguity flag."""
    catalog = list((policy.get("subjects") or {}).get("catalog") or [])
    id_pattern = str((policy.get("subjects") or {}).get("id_pattern") or "")
    found = []
    blob = text or ""
    if id_pattern:
        for match in re.findall(id_pattern, blob, flags=re.I):
            value = match if isinstance(match, str) else match[0]
            for item in catalog:
                if str(item.get("id") or "").lower() == value.lower() and item["id"] not in found:
                    found.append(item["id"])
    lowered = blob.lower()
    named = []
    for item in catalog:
        name = str(item.get("name") or "").strip()
        if name and name.lower() in lowered and item["id"] not in named:
            named.append(item["id"])
    for subject_id in named:
        if subject_id not in found:
            found.append(subject_id)
    if len(named) > 1 and len(found) > 1:
        return found, "multiple"
    close = str((policy.get("subjects") or {}).get("ambiguous_pattern") or "")
    if close and re.search(close, blob, flags=re.I) and not found:
        return [], "ambiguous"
    return found, "ok"
