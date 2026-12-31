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






































def subject_names(policy: dict, ids: list[str]) -> list[str]:
    catalog = catalog_by_id(policy)
    names = []
    for subject_id in ids:
        item = catalog.get(subject_id) or {}
        names.append(str(item.get("name") or subject_id))
    return names
