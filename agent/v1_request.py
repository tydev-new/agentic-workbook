"""Understand a V1 question from policy, not from dataset vocabulary.

The Policy Checker uses this reading to decide whether an official answer
would cover everything the user asked. Subject ids are never taken from
catalog lookup queries.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher

from agent.v1_policy import catalog_by_id, compile_patterns, detect_metrics

FOLLOW_UP_DEFAULT = r"\b(?:that|those|it|them|same|also|what about|compare that)\b"
EXCLUDE_DEFAULT = r"\b(?:except|excluding|exclude|without|other than|not including)\b"
ALL_DEFAULT = r"\b(?:every|all)\b"
YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _tokens(text: str) -> list[str]:
    return [item for item in re.findall(r"[a-z0-9]+", _norm(text)) if len(item) > 1]


def history_user_text(history) -> str:
    parts = []
    for turn in history or []:
        if isinstance(turn, dict) and str(turn.get("role") or "user").lower() == "user":
            content = str(turn.get("content") or "").strip()
            if content:
                parts.append(content)
    return " ".join(parts).strip()


def last_history_turn(history) -> str:
    for turn in reversed(history or []):
        if isinstance(turn, dict) and str(turn.get("role") or "user").lower() == "user":
            content = str(turn.get("content") or "").strip()
            if content:
                return content
    return ""


def role_permissions(policy: dict, role: str) -> dict:
    configured = (policy.get("role_permissions") or {}).get(role)
    if isinstance(configured, dict):
        return configured
    allowed = {str(item).strip().lower() for item in policy.get("allowed_roles") or []}
    exploratory = ((policy.get("exploratory") or {}).get("roles") or {}).get(role) or {}
    metrics = list((policy.get("metrics") or {}).keys()) if role in allowed else []
    return {
        "official": role in allowed,
        "metrics": metrics,
        "exploratory": bool(exploratory) or role in allowed,
        "columns": list(exploratory.get("columns") or []),
    }


def detect_request_metrics(text: str, policy: dict) -> list[str]:
    """Detect metrics, including percent markers and negated aliases."""
    blob = text or ""
    found = detect_metrics(blob, policy)
    markers = [str(item) for item in policy.get("percent_markers") or ["%", "percent", "percentage", "pct", "rate"]]
    upgraded = []
    for metric_id in found:
        spec = (policy.get("metrics") or {}).get(metric_id) or {}
        percent_metric = str(spec.get("percent_metric") or "")
        if percent_metric and _marker_near_alias(blob, spec, markers):
            if percent_metric not in upgraded:
                upgraded.append(percent_metric)
            continue
        if metric_id not in upgraded:
            upgraded.append(metric_id)
    negated = _negated_metrics(blob, policy)
    return [item for item in upgraded if item not in negated]


def _marker_near_alias(text: str, spec: dict, markers: list[str]) -> bool:
    aliases = list(spec.get("aliases") or [])
    aliases.append(str(spec.get("label") or ""))
    lowered = text.lower()
    for alias in aliases:
        alias = str(alias).strip().lower()
        if not alias:
            continue
        start = 0
        while True:
            index = lowered.find(alias, start)
            if index < 0:
                break
            window = lowered[index : index + len(alias) + 16]
            for marker in markers:
                token = str(marker).lower()
                if token == "%" and "%" in window:
                    return True
                if token != "%" and re.search(r"\b" + re.escape(token) + r"\b", window):
                    return True
            start = index + len(alias)
    return False


def _negated_metrics(text: str, policy: dict) -> set[str]:
    negated = set()
    markers = [str(item) for item in policy.get("negation_markers") or ["not", "instead of", "rather than"]]
    lowered = text.lower()
    for metric_id, spec in (policy.get("metrics") or {}).items():
        aliases = list(spec.get("aliases") or []) + list(spec.get("negation_aliases") or [])
        aliases.append(str(spec.get("label") or ""))
        for alias in aliases:
            alias = str(alias).strip().lower()
            if not alias:
                continue
            for marker in markers:
                pattern = r"\b" + re.escape(marker.lower()) + r"\b(?:\W+\w+){0,3}\W+" + re.escape(alias) + r"\b"
                if re.search(pattern, lowered):
                    negated.add(metric_id)
    return negated


def _exact_subjects(text: str, policy: dict) -> list[str]:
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
    for item in catalog:
        name = str(item.get("name") or "").strip()
        if name and name.lower() in lowered and item["id"] not in found:
            found.append(item["id"])
    return found


def _close_subjects(text: str, policy: dict) -> list[str]:
    catalog = list((policy.get("subjects") or {}).get("catalog") or [])
    threshold = float((policy.get("subjects") or {}).get("fuzzy_threshold") or 0.78)
    asked = _tokens(text)
    if not asked:
        return []
    close = []
    for item in catalog:
        name = str(item.get("name") or "")
        name_tokens = _tokens(name)
        if not name_tokens:
            continue
        overlap = [token for token in asked if token in name_tokens]
        partial = bool(overlap) and (set(overlap) == set(asked) or set(overlap) == set(name_tokens) or len(overlap) >= 1 and any(len(token) >= 5 for token in overlap))
        ratio = SequenceMatcher(None, _norm(text), _norm(name)).ratio()
        token_ratio = max((SequenceMatcher(None, token, other).ratio() for token in asked for other in name_tokens), default=0)
        if partial or ratio >= threshold or token_ratio >= 0.86:
            close.append(item["id"])
    return close


def resolve_subjects(prompt: str, history, policy: dict) -> dict:
    """Resolve catalog subjects from the current turn and earlier user turns."""
    subjects_cfg = policy.get("subjects") or {}
    ambiguous_pattern = str(subjects_cfg.get("ambiguous_pattern") or "")
    if ambiguous_pattern and re.search(ambiguous_pattern, prompt or "", flags=re.I) and not _exact_subjects(prompt, policy):
        return {"ids": [], "excluded": [], "status": "ambiguous", "all_subjects": False}

    exact = _exact_subjects(prompt, policy)
    close = [] if exact else _close_subjects(prompt, policy)
    follow_re = re.compile(str(policy.get("follow_up_pattern") or FOLLOW_UP_DEFAULT), re.I)
    exclude_re = re.compile(str((policy.get("operations") or {}).get("exclude", {}).get("pattern") or EXCLUDE_DEFAULT), re.I)
    all_re = re.compile(str((policy.get("operations") or {}).get("all_subjects", {}).get("pattern") or ALL_DEFAULT), re.I)
    history_text = last_history_turn(history) or history_user_text(history)
    history_ids = _exact_subjects(history_text, policy) if history_text else []

    excluded = []
    if exclude_re.search(prompt or ""):
        excluded = list(exact or close)
        exact = [item for item in exact if item not in excluded]
        close = [item for item in close if item not in excluded]

    status = "ok"
    ids = list(exact)
    if not ids and close:
        if len(close) > 1:
            status = "ambiguous"
        else:
            status = "partial"
            ids = list(close)
    if not ids and history_ids and (follow_re.search(prompt or "") or detect_request_metrics(prompt, policy) or exclude_re.search(prompt or "")):
        ids = list(history_ids)
        status = "ok"
    if follow_re.search(prompt or "") and history_ids:
        for item in history_ids:
            if item not in ids and item not in excluded:
                ids.append(item)

    catalog_ids = [str(item.get("id") or "") for item in subjects_cfg.get("catalog") or []]
    all_subjects = bool(all_re.search(prompt or "") or (exclude_re.search(prompt or "") and not ids and not excluded and history_ids))
    if exclude_re.search(prompt or "") and excluded and (all_re.search(prompt or "") or not ids):
        ids = [item for item in catalog_ids if item not in set(excluded)]
        all_subjects = True
        status = "ok"
    elif all_re.search(prompt or "") and not ids:
        ids = list(catalog_ids)
        all_subjects = True

    if not ids and status == "ok":
        status = "missing"
    return {"ids": ids, "excluded": excluded, "status": status, "all_subjects": all_subjects}


def detect_operations(text: str, policy: dict) -> list[str]:
    found = []
    operations = policy.get("operations") or {
        "compare": {"pattern": r"\b(?:compare|versus|vs\.?|against|side by side)\b"},
        "difference": {"pattern": r"\b(?:difference|gap|delta|minus)\b"},
        "ratio": {"pattern": r"\b(?:ratio|divided by)\b"},
        "rank": {"pattern": r"\b(?:rank|ranking|best to worst|highest to lowest)\b"},
        "exclude": {"pattern": EXCLUDE_DEFAULT},
    }
    for name, spec in operations.items():
        pattern = str((spec or {}).get("pattern") or "")
        if pattern and re.search(pattern, text or "", flags=re.I):
            found.append(name)
    return found


def detect_breakdown(text: str, policy: dict) -> dict | None:
    dimensions = list(policy.get("dimensions") or [])
    for item in dimensions:
        aliases = list(item.get("aliases") or [])
        aliases.append(str(item.get("id") or ""))
        for alias in aliases:
            alias = str(alias).strip()
            if alias and re.search(r"\b" + re.escape(alias) + r"\b", text or "", flags=re.I):
                return item
        pattern = str(item.get("pattern") or "")
        if pattern and re.search(pattern, text or "", flags=re.I):
            return item
    for item in compile_patterns((policy.get("exploratory") or {}).get("patterns")):
        if item["regex"].search(text or "") and item.get("dimension"):
            return {"id": item.get("dimension"), "official": False, "exploratory_roles": item.get("exploratory_roles")}
    return None


def detect_unofficial_column(text: str, policy: dict) -> str | None:
    for column in policy.get("unofficial_columns") or []:
        name = str(column.get("id") or column.get("name") or "")
        aliases = list(column.get("aliases") or [])
        if name:
            aliases.append(name.replace("_", " "))
        for alias in aliases:
            if alias and re.search(r"\b" + re.escape(str(alias)) + r"\b", text or "", flags=re.I):
                if not detect_request_metrics(text, policy):
                    return name or str(alias)
    return None


def detect_unsupported(text: str, policy: dict) -> dict | None:
    for item in compile_patterns(policy.get("unsupported_patterns")):
        if item["regex"].search(text or ""):
            return item
    allowed_years = {str(item) for item in policy.get("allowed_years") or []}
    if allowed_years:
        for year in YEAR_RE.findall(text or ""):
            if year not in allowed_years:
                return {
                    "id": "year",
                    "reason": "missing_data",
                    "outcome": "stop",
                    "message": "That year is outside the governed dataset. No estimate is used.",
                }
    return None


def understand(prompt: str, history, policy: dict) -> dict:
    subjects = resolve_subjects(prompt, history, policy)
    history_text = history_user_text(history)
    metrics = detect_request_metrics(prompt, policy)
    if not metrics and history_text:
        metrics = detect_request_metrics(history_text, policy)
    return {
        "metrics": metrics,
        "subjects": subjects,
        "operations": detect_operations(prompt, policy),
        "breakdown": detect_breakdown(prompt, policy),
        "unofficial_column": detect_unofficial_column(prompt, policy),
        "unsupported": detect_unsupported(prompt, policy),
        "exploratory": _first_exploratory(prompt, policy),
    }


def _first_exploratory(prompt: str, policy: dict) -> dict | None:
    for item in compile_patterns((policy.get("exploratory") or {}).get("patterns")):
        if item["regex"].search(prompt or ""):
            return item
    return None


def requested_restricted(prompt: str, policy: dict, role: str) -> bool:
    """True when the request names a metric or column this role cannot see."""
    perms = role_permissions(policy, role)
    allowed_metrics = {str(item) for item in perms.get("metrics") or []}
    allowed_columns = {str(item) for item in perms.get("columns") or []}
    metrics = detect_request_metrics(prompt, policy)
    if metrics and not perms.get("official") and not _first_exploratory(prompt, policy):
        return True
    for metric_id in metrics:
        if allowed_metrics and metric_id not in allowed_metrics:
            return True
        spec = (policy.get("metrics") or {}).get(metric_id) or {}
        if spec.get("restricted") and metric_id not in allowed_metrics:
            return True
    column = detect_unofficial_column(prompt, policy)
    if column and allowed_columns and column not in allowed_columns and not perms.get("official"):
        return True
    breakdown = detect_breakdown(prompt, policy)
    if breakdown:
        official = bool(breakdown.get("official"))
        official_roles = {str(item).strip().lower() for item in breakdown.get("official_roles") or []}
        exploratory_roles = {str(item).strip().lower() for item in breakdown.get("exploratory_roles") or []}
        if official and official_roles and role not in official_roles:
            return True
        if not official and exploratory_roles and role not in exploratory_roles and role not in official_roles:
            return True
    return False


def subject_names(policy: dict, ids: list[str]) -> list[str]:
    catalog = catalog_by_id(policy)
    names = []
    for subject_id in ids:
        item = catalog.get(subject_id) or {}
        names.append(str(item.get("name") or subject_id))
    return names
