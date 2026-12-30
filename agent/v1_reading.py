"""Parse the structured READING block from an AWS Context answer.

Items and metrics come only from this block. Phrase rules may later block
or lower the answer. They do not fill the block.
"""

from __future__ import annotations

import re

REQUIRED_FIELDS = (
    "items_included",
    "items_excluded",
    "metrics",
    "operation",
    "breakdown",
    "period",
    "filters",
    "followup",
    "advice_requested",
    "ambiguous",
    "unanswered",
    "rank_order",
)
OPERATIONS = {"single", "compare", "difference", "ratio", "rank", "breakdown"}
FOLLOWUPS = {"none", "replace", "add", "keep", "unclear"}
RANK_ORDERS = {"high_to_low", "low_to_high", "none"}
YES_NO = {"yes", "no"}
BLOCK_RE = re.compile(r"READING\s*(.*?)\s*END_READING", re.I | re.S)


class ReadingError(ValueError):
    """The reading block is missing, malformed, or uses unknown values."""


def _split_list(value: str) -> list[str]:
    text = (value or "").strip()
    if text.lower() == "none":
        return []
    parts = [part.strip() for part in text.split(",")]
    if any(not part for part in parts):
        raise ReadingError("A READING list contains a blank value.")
    return parts


def catalog_index(policy: dict) -> dict[str, str]:
    """Map exact catalog ids and exact catalog names to ids."""
    index = {}
    for item in (policy.get("subjects") or {}).get("catalog") or []:
        subject_id = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        if subject_id:
            index[subject_id.lower()] = subject_id
        if name:
            index[name.lower()] = subject_id
    return index


def resolve_catalog_entry(value: str, policy: dict) -> str:
    found = catalog_index(policy).get(str(value or "").strip().lower())
    if not found:
        raise ReadingError(f"Unknown catalog entry {value}.")
    return found


def parse_reading(answer: str, policy: dict) -> dict:
    text = answer or ""
    matches = list(BLOCK_RE.finditer(text))
    if len(matches) != 1:
        raise ReadingError("The answer does not contain exactly one READING block.")
    if text[matches[0].end() :].strip():
        raise ReadingError("The READING block must be the end of the answer.")
    fields = {}
    for raw_line in matches[0].group(1).splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if ":" not in line:
            raise ReadingError("The READING block has a line that is not a field.")
        key, value = line.split(":", 1)
        key = key.strip().lower()
        value = value.strip()
        if key not in REQUIRED_FIELDS:
            raise ReadingError(f"Unknown READING field {key}.")
        if key in fields:
            raise ReadingError(f"Duplicate READING field {key}.")
        if not value:
            raise ReadingError(f"READING field {key} is blank.")
        fields[key] = value
    missing = [key for key in REQUIRED_FIELDS if key not in fields]
    if missing:
        raise ReadingError("The READING block is missing " + ", ".join(missing) + ".")

    included_raw = _split_list(fields["items_included"])
    excluded_raw = _split_list(fields["items_excluded"])
    use_all = len(included_raw) == 1 and included_raw[0].lower() == "all"
    if any(item.lower() == "all" for item in included_raw) and not use_all:
        raise ReadingError("all must be the only items_included value.")

    excluded = []
    for item in excluded_raw:
        resolved = resolve_catalog_entry(item, policy)
        if resolved in excluded:
            raise ReadingError(f"Duplicate item id {resolved}.")
        excluded.append(resolved)

    included = []
    if use_all:
        order = [str(item.get("id") or "") for item in (policy.get("subjects") or {}).get("catalog") or []]
        included = [item for item in order if item and item not in set(excluded)]
    else:
        for item in included_raw:
            resolved = resolve_catalog_entry(item, policy)
            if resolved in included:
                raise ReadingError(f"Duplicate item id {resolved}.")
            included.append(resolved)

    metrics = []
    known_metrics = set((policy.get("metrics") or {}).keys())
    for metric in _split_list(fields["metrics"]):
        if metric not in known_metrics:
            raise ReadingError(f"Unknown metric {metric}.")
        if metric in metrics:
            raise ReadingError(f"Duplicate metric {metric}.")
        metrics.append(metric)

    operations = []
    for operation in _split_list(fields["operation"]):
        operation = operation.lower()
        if operation not in OPERATIONS:
            raise ReadingError(f"Unknown operation {operation}.")
        if operation in operations:
            raise ReadingError(f"Duplicate operation {operation}.")
        operations.append(operation)
    if not operations:
        raise ReadingError("operation is blank.")

    rank_order = fields["rank_order"].strip().lower()
    if rank_order not in RANK_ORDERS:
        raise ReadingError(f"Unknown rank order {rank_order}.")
    followup = fields["followup"].strip().lower()
    if followup not in FOLLOWUPS:
        raise ReadingError(f"Unknown followup {followup}.")
    advice = fields["advice_requested"].strip().lower()
    if advice not in YES_NO:
        raise ReadingError("advice_requested must be yes or no.")

    breakdown = fields["breakdown"].strip()
    if breakdown.lower() == "none":
        breakdown = ""

    ambiguous = fields["ambiguous"].strip()
    if ambiguous.lower() == "none":
        ambiguous = ""
    unanswered = fields["unanswered"].strip()
    if unanswered.lower() == "none":
        unanswered = ""

    return {
        "items_included": included,
        "items_excluded": excluded,
        "included_raw": included_raw,
        "used_all": use_all,
        "metrics": metrics,
        "operations": operations,
        "breakdown": breakdown,
        "period": fields["period"].strip(),
        "filters": fields["filters"].strip(),
        "followup": followup,
        "advice_requested": advice == "yes",
        "ambiguous": ambiguous,
        "unanswered": unanswered,
        "rank_order": rank_order,
    }


def exact_named_items(text: str, policy: dict) -> list[str]:
    """Exact catalog ids and exact catalog names in one message."""
    found = []
    blob = text or ""
    for item in (policy.get("subjects") or {}).get("catalog") or []:
        subject_id = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        if subject_id and re.search(r"(?<![A-Za-z0-9_])" + re.escape(subject_id) + r"(?![A-Za-z0-9_])", blob, flags=re.I):
            if subject_id not in found:
                found.append(subject_id)
        elif name and re.search(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])", blob, flags=re.I):
            if subject_id not in found:
                found.append(subject_id)
    return found


def exact_named_metrics(text: str, policy: dict) -> list[str]:
    """Exact metric ids, labels, and aliases. Used only to block a follow-up."""
    found = []
    blob = (text or "").lower()
    for metric_id, spec in (policy.get("metrics") or {}).items():
        names = [metric_id, str(spec.get("label") or "")]
        names.extend(str(item) for item in spec.get("aliases") or [])
        for name in names:
            token = name.strip().lower()
            if token and token in blob and metric_id not in found:
                found.append(metric_id)
    return found
