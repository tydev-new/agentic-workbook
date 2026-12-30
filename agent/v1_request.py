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
    """Detect metrics, including percent markers, synonyms, and negated aliases."""
    blob = text or ""
    found = detect_metrics(blob, policy)
    lowered = blob.lower()
    synonyms = []
    for metric_id, spec in (policy.get("metrics") or {}).items():
        for synonym in spec.get("synonyms") or []:
            phrase = str(synonym).strip().lower()
            if phrase:
                synonyms.append((len(phrase), metric_id, phrase))
    synonyms.sort(reverse=True)
    for _length, metric_id, phrase in synonyms:
        if phrase in lowered and metric_id not in found:
            found.append(metric_id)
            break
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


def _name_score(text: str, name: str) -> float:
    asked = _tokens(text)
    name_tokens = _tokens(name)
    if not asked or not name_tokens:
        return 0.0
    width = len(name_tokens)
    best = 0.0
    for size in {max(1, width - 1), width, width + 1}:
        if size > len(asked):
            continue
        for index in range(0, len(asked) - size + 1):
            window = " ".join(asked[index : index + size])
            best = max(best, SequenceMatcher(None, window, " ".join(name_tokens)).ratio())
    return best


def _close_subjects(text: str, policy: dict) -> list[str]:
    catalog = list((policy.get("subjects") or {}).get("catalog") or [])
    threshold = float((policy.get("subjects") or {}).get("fuzzy_threshold") or 0.84)
    scored = []
    for item in catalog:
        score = _name_score(text, str(item.get("name") or ""))
        if score >= threshold:
            scored.append((score, item["id"]))
    scored.sort(reverse=True)
    if not scored:
        return []
    if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.06:
        return [item[1] for item in scored]
    return [scored[0][1]]


def _exclude_pattern(policy: dict) -> str:
    configured = str((policy.get("operations") or {}).get("exclude", {}).get("pattern") or "")
    extra = str(policy.get("exclude_pattern") or "")
    return extra or configured or (
        r"\b(?:except|excluding|exclude|without|other than|not including|leave out|leaving out|"
        r"skip|skipping|omit|omitting|drop|ignore|but not|please leave)\b"
    )


def _split_exclusion(prompt: str, policy: dict) -> tuple[str, str]:
    pattern = _exclude_pattern(policy)
    match = re.search(pattern, prompt or "", flags=re.I)
    if not match:
        # "leave X out" / "X out of Y"
        leave = re.search(r"\bleave\s+(.+?)\s+out\b", prompt or "", flags=re.I)
        if leave:
            return (prompt or "").replace(leave.group(0), " "), leave.group(1)
        return prompt or "", ""
    return (prompt or "")[: match.start()], (prompt or "")[match.end() :]


def _unique_close(text: str, policy: dict) -> tuple[list[str], str]:
    close = _close_subjects(text, policy)
    if not close:
        return [], "missing"
    if len(close) > 1:
        return close, "ambiguous"
    return close, "corrected"


def resolve_subjects(prompt: str, history, policy: dict) -> dict:
    """Resolve catalog subjects from the current turn and earlier user turns."""
    subjects_cfg = policy.get("subjects") or {}
    ambiguous_pattern = str(subjects_cfg.get("ambiguous_pattern") or "")
    uncertainty = str(policy.get("uncertainty_pattern") or r"\b(?:not sure|unsure|which one|i mean|maybe)\b")
    if ambiguous_pattern and re.search(ambiguous_pattern, prompt or "", flags=re.I) and not _exact_subjects(prompt, policy):
        return {"ids": [], "excluded": [], "status": "ambiguous", "all_subjects": False, "corrected": ""}

    include_text, exclude_text = _split_exclusion(prompt, policy)
    exact = _exact_subjects(include_text, policy)
    excluded = _exact_subjects(exclude_text, policy) if exclude_text else []
    if exclude_text and not excluded:
        close_excluded, close_status = _unique_close(exclude_text, policy)
        if close_status == "ambiguous":
            return {"ids": [], "excluded": [], "status": "ambiguous", "all_subjects": False, "corrected": ""}
        excluded = close_excluded

    follow_re = re.compile(str(policy.get("follow_up_pattern") or FOLLOW_UP_DEFAULT), re.I)
    all_re = re.compile(str((policy.get("operations") or {}).get("all_subjects", {}).get("pattern") or ALL_DEFAULT), re.I)
    history_text = last_history_turn(history) or history_user_text(history)
    history_ids = _exact_subjects(history_text, policy) if history_text else []

    status = "ok"
    corrected = ""
    ids = [item for item in exact if item not in set(excluded)]
    if not ids and not exact:
        close_ids, close_status = _unique_close(include_text, policy)
        close_ids = [item for item in close_ids if item not in set(excluded)]
        if close_status == "ambiguous" or (close_status == "corrected" and re.search(uncertainty, prompt or "", flags=re.I)):
            status = "ambiguous"
            ids = []
        elif close_status == "corrected":
            ids = close_ids
            status = "corrected"
            corrected = close_ids[0]
    if re.search(uncertainty, prompt or "", flags=re.I) and status != "ok":
        status = "ambiguous"
        ids = []
    if not ids and history_ids and (follow_re.search(prompt or "") or detect_request_metrics(prompt, policy) or exclude_text):
        ids = [item for item in history_ids if item not in set(excluded)]
        status = "ok"
    if follow_re.search(prompt or "") and history_ids:
        for item in history_ids:
            if item not in ids and item not in excluded:
                ids.append(item)

    catalog_ids = [str(item.get("id") or "") for item in subjects_cfg.get("catalog") or []]
    wants_all = bool(all_re.search(include_text or "") or all_re.search(prompt or ""))
    if excluded and wants_all:
        ids = [item for item in catalog_ids if item not in set(excluded)]
        status = "ok"
    elif excluded and not ids and not wants_all:
        status = "ambiguous"
    elif wants_all and not ids:
        ids = list(catalog_ids)
        status = "ok"

    if not ids and status == "ok":
        status = "missing"
    return {
        "ids": ids,
        "excluded": excluded,
        "status": status,
        "all_subjects": wants_all,
        "corrected": corrected,
    }


def detect_operations(text: str, policy: dict) -> list[str]:
    found = []
    operations = policy.get("operations") or {
        "compare": {"pattern": r"\b(?:compare|versus|vs\.?|against|side by side)\b"},
        "difference": {"pattern": r"\b(?:difference|gap|delta|minus)\b"},
        "ratio": {"pattern": r"\b(?:ratio|divided by)\b"},
        "rank": {"pattern": r"\b(?:rank|ranking|best to worst|highest to lowest)\b"},
        "exclude": {"pattern": _exclude_pattern(policy)},
    }
    for name, spec in operations.items():
        pattern = str((spec or {}).get("pattern") or "")
        if pattern and re.search(pattern, text or "", flags=re.I):
            found.append(name)
    return found


def detect_breakdown(text: str, policy: dict) -> dict | None:
    follow = str(policy.get("breakdown_follow_up_pattern") or r"\b(?:break that down|break it down|split that|split it)\b")
    dimensions = list(policy.get("dimensions") or [])
    for item in dimensions:
        aliases = list(item.get("aliases") or [])
        aliases.extend(["by " + str(item.get("id") or ""), "per " + str(item.get("id") or ""), "each " + str(item.get("id") or "")])
        for alias in aliases:
            alias = str(alias).strip()
            if alias and re.search(r"\b" + re.escape(alias) + r"\b", text or "", flags=re.I):
                return item
        pattern = str(item.get("pattern") or "")
        if pattern and re.search(pattern, text or "", flags=re.I):
            return item
    if follow and re.search(follow, text or "", flags=re.I):
        return {"id": "breakdown", "official": False, "exploratory_roles": [], "follow_up": True}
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
    for item in compile_patterns(policy.get("period_patterns")):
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


def detect_recommendation(text: str, policy: dict) -> dict | None:
    for item in compile_patterns(policy.get("recommendation_patterns")):
        if item["regex"].search(text or ""):
            return item
    return None


def understand(prompt: str, history, policy: dict) -> dict:
    subjects = resolve_subjects(prompt, history, policy)
    history_text = history_user_text(history)
    prompt_metrics = detect_request_metrics(prompt, policy)
    metrics = list(prompt_metrics)
    if not metrics and history_text:
        metrics = detect_request_metrics(history_text, policy)
    breakdown = detect_breakdown(prompt, policy)
    if not breakdown and history_text:
        follow = str(policy.get("breakdown_follow_up_pattern") or r"\b(?:break that down|break it down|split that|split it)\b")
        if re.search(follow, prompt or "", flags=re.I):
            breakdown = detect_breakdown(history_text, policy) or {
                "id": "breakdown",
                "official": False,
                "exploratory_roles": [],
                "follow_up": True,
            }
    return {
        "metrics": metrics,
        "prompt_metrics": prompt_metrics,
        "subjects": subjects,
        "operations": detect_operations(prompt, policy),
        "breakdown": breakdown,
        "unofficial_column": detect_unofficial_column(prompt, policy),
        "unsupported": detect_unsupported(prompt, policy),
        "recommendation": detect_recommendation(prompt, policy),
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
