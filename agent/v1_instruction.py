"""Build the V1 retrieval instruction from policy and ontology data.

The subject type, default period, metric ids, and breakdown dimensions come
from those files. The instruction must stay within 2048 characters.
"""

from __future__ import annotations

import re

INSTRUCTION_MARK = "AGENTICWORKBOOK_V1_READING"
INSTRUCTION_LIMIT = 2048


def subject_type_from_ontology(ontology_text: str, fallback: str) -> str:
    labels = re.findall(r'rdfs:label\s+"([^"]+)"', ontology_text or "")
    wanted = (fallback or "").strip().lower()
    for label in labels:
        if label.strip().lower() == wanted:
            return label.strip()
    return fallback or "item"


def _period_choices(policy: dict) -> str:
    choices = []
    default = str(policy.get("default_period") or "default")
    choices.append(default)
    for spec in (policy.get("metrics") or {}).values():
        for item in spec.get("default_periods") or []:
            text = str(item).strip()
            if text and text not in choices:
                choices.append(text)
    choices.extend(["catalog selection", "other", "unclear"])
    return ", ".join(choices)


def build_retrieval_instruction(policy: dict, ontology_text: str = "") -> str:
    subjects = policy.get("subjects") or {}
    noun = subject_type_from_ontology(ontology_text, str(subjects.get("item_noun") or "item"))
    dimensions = ", ".join(str(item.get("id")) for item in policy.get("dimensions") or [] if item.get("id")) or "none"
    metrics = ", ".join((policy.get("metrics") or {}).keys()) or "none"
    periods = _period_choices(policy)
    years = ", ".join(str(item) for item in policy.get("allowed_years") or []) or "none"
    text = "\n".join(
        [
            INSTRUCTION_MARK,
            "Use only tables in this context.",
            f"Catalog subject type: {noun}. Official metrics: {metrics}.",
            "End with one READING block:",
            "READING",
            "items_included: catalog ids, all, or none",
            "items_excluded: catalog ids, or none",
            "item_identification: each included id as id=exact, id=partial, or id=unclear",
            "candidates: ids that fit an unclear item, or none",
            "metrics: official metric ids, none, other, or unclear",
            "operation: every requested one of single, compare, difference, ratio, rank, breakdown, average, total",
            "rank_count: none, all, or how many ranked items are asked",
            f"breakdown: none, {dimensions}, other, or unclear",
            f"period: {periods}",
            f"requested_period: none, {years}, other, or unclear",
            "filters: dimension = include value, dimension != exclude value, or none",
            "items_followup, metrics_followup, breakdown_followup, filter_followup, period_followup: none, keep, replace, add, or unclear",
            "refers_to: none, latest, or a recorded turn number",
            "item_reference: none, positions in SESSION_ITEMS, or unclear",
            "followup: none, replace, add, keep, or unclear",
            "advice_requested: yes or no",
            "restricted: none, denied for contact data, or unclear",
            "request_kind: official, exploratory, mixed, other, or unclear",
            "ambiguous: none, or what is unclear",
            "unanswered: none, other, or the unanswered part",
            "rank_order: high_to_low, low_to_high, or none",
            "END_READING",
            "exact: name or id. partial: one partial match. unclear: several fit, or the pick is tentative; list candidates.",
            "add keeps earlier values, replace drops them, keep leaves them. On replace, items_included and metrics are the full set to use afterward.",
            "No carry from refused or unclear turns, or refers_to none.",
            "requested_period: the year asked for; other if another period is named; unclear if ambiguous.",
            "item_reference: unclear if the earlier item meant is uncertain.",
            "breakdown is a dimension. mixed only if an official total and a breakdown are both asked. other stops. unclear asks.",
        ]
    )
    if len(text) > INSTRUCTION_LIMIT:
        raise ValueError(f"Retrieval instruction is {len(text)} characters; the limit is {INSTRUCTION_LIMIT}.")
    return text
