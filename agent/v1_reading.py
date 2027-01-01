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
OPTIONAL_FIELDS = (
    "item_identification",
    "candidates",
    "items_followup",
    "metrics_followup",
    "request_kind",
    "restricted",
    "breakdown_followup",
    "filter_followup",
    "period_followup",
    "refers_to",
    "rank_count",
    "requested_period",
    "item_reference",
    "raw_measures",
    "period_start",
    "period_end",
)
IDENTIFICATIONS = {"exact", "partial", "unclear"}
FOLLOWUP_ACTIONS = {"none", "keep", "replace", "add", "unclear"}
REQUEST_KINDS = {"official", "exploratory", "mixed", "other", "unclear"}
RESTRICTED = {"none", "denied", "denied for contact data", "unclear"}
OPERATIONS = {"single", "compare", "difference", "ratio", "rank", "breakdown", "average", "total"}
FOLLOWUPS = {"none", "replace", "add", "keep", "unclear"}
RANK_ORDERS = {"high_to_low", "low_to_high", "none"}
YES_NO = {"yes", "no"}
BLOCK_RE = re.compile(r"(?:^|\n)[ \t]*READING[ \t]*\r?\n(.*?)\r?\n[ \t]*END_READING", re.I | re.S)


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
    # Trailing text after a valid END_READING block is tolerated.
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
        if key not in REQUIRED_FIELDS and key not in OPTIONAL_FIELDS:
            continue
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
    metric_choice = ""
    known_metrics = set((policy.get("metrics") or {}).keys())
    for metric in _split_list(fields["metrics"]):
        if metric.lower() in {"other", "unclear"}:
            metric_choice = metric.lower()
            continue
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
    if ambiguous.lower() in ("none", "false", "no", "null"):
        ambiguous = ""
    unanswered = fields["unanswered"].strip()
    if unanswered.lower() in ("none", "false", "no", "null"):
        unanswered = ""

    identification = {}
    identification_unclear = False
    if "item_identification" in fields:
        raw_ident = fields["item_identification"].strip()
        if raw_ident.lower() == "unclear":
            identification_unclear = True
        elif raw_ident.lower() != "none":
            for part in raw_ident.split(","):
                piece = part.strip()
                if not piece:
                    continue
                if "=" not in piece:
                    raise ReadingError("item_identification must be id=exact, id=partial, or id=unclear.")
                item, kind = piece.split("=", 1)
                kind = kind.strip().lower()
                if kind not in IDENTIFICATIONS:
                    raise ReadingError(f"Unknown item identification {kind}.")
                if item.strip().lower() == "all":
                    identification["all"] = kind
                    continue
                resolved = resolve_catalog_entry(item.strip(), policy)
                identification[resolved] = kind
                if kind == "unclear":
                    identification_unclear = True

    candidates = []
    if "candidates" in fields and fields["candidates"].strip().lower() != "none":
        for item in _split_list(fields["candidates"]):
            resolved = resolve_catalog_entry(item, policy)
            if resolved not in candidates:
                candidates.append(resolved)

    def _follow_action(name, fallback):
        if name not in fields:
            return fallback
        value = fields[name].strip().lower()
        if value not in FOLLOWUP_ACTIONS:
            raise ReadingError(f"Unknown {name} {value}.")
        return value

    items_followup = _follow_action("items_followup", followup)
    metrics_followup = _follow_action("metrics_followup", followup)
    breakdown_followup = _follow_action("breakdown_followup", "none")
    filter_followup = _follow_action("filter_followup", "none")
    period_followup = _follow_action("period_followup", "none")
    refers_to = "none"
    refers_stated = "refers_to" in fields
    if "refers_to" in fields:
        refers_to = fields["refers_to"].strip().lower()
        if refers_to not in {"none", "latest"} and not refers_to.isdigit():
            raise ReadingError(f"Unknown refers_to {refers_to}.")

    request_kind = ""
    if "request_kind" in fields:
        request_kind = fields["request_kind"].strip().lower()
        if request_kind not in REQUEST_KINDS:
            raise ReadingError(f"Unknown request_kind {request_kind}.")

    restricted = "none"
    if "restricted" in fields:
        restricted = fields["restricted"].strip().lower()
        if restricted not in RESTRICTED:
            raise ReadingError(f"Unknown restricted {restricted}.")
        if restricted == "denied for contact data":
            restricted = "denied"

    rank_count = "none"
    if "rank_count" in fields:
        rank_count = fields["rank_count"].strip().lower()
        if rank_count not in {"none", "all"} and not rank_count.isdigit():
            rank_count = "unclear"
    requested_period = "none"
    if "requested_period" in fields:
        requested_period = fields["requested_period"].strip().lower()
        if not requested_period:
            requested_period = "none"
    item_reference = "none"
    if "item_reference" in fields:
        item_reference = fields["item_reference"].strip().lower()
        if not item_reference:
            item_reference = "none"

    return {
        "rank_count": rank_count,
        "requested_period": requested_period,
        "item_reference": item_reference,
        "items_included": included,
        "metric_choice": metric_choice,
        "identification": identification,
        "identification_unclear": identification_unclear,
        "candidates": candidates,
        "items_followup": items_followup,
        "metrics_followup": metrics_followup,
        "breakdown_followup": breakdown_followup,
        "filter_followup": filter_followup,
        "period_followup": period_followup,
        "refers_to": refers_to,
        "refers_stated": refers_stated,
        "request_kind": request_kind,
        "raw_measures": _split_list(fields["raw_measures"]) if "raw_measures" in fields else [],
        "restricted": restricted,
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
