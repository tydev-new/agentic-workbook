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


def build_retrieval_instruction(policy: dict, ontology_text: str = "") -> str:
    subjects = policy.get("subjects") or {}
    noun = subject_type_from_ontology(ontology_text, str(subjects.get("item_noun") or "item"))
    period = str(policy.get("default_period") or "default")
    dimensions = ", ".join(str(item.get("id")) for item in policy.get("dimensions") or [] if item.get("id")) or "none"
    metrics = ", ".join((policy.get("metrics") or {}).keys()) or "none"
    text = "\n".join(
        [
            INSTRUCTION_MARK,
            "Use only the tables in this agent context. Official metrics are listed as metric nodes. If requested data is missing, say so and do not estimate. Report computed values and cite the metric definition.",
            f"The catalog subject type is {noun}. Official metrics: {metrics}.",
            "End every answer with exactly one block describing what the latest question asks for:",
            "READING",
            "items_included: catalog ids to include, comma separated; write all if the question covers every catalog item",
            "items_excluded: catalog ids to leave out, comma separated, or none",
            "metrics: official metric ids, or none",
            "operation: comma separated list from single, compare, difference, ratio, rank, breakdown",
            "breakdown: none, or the breakdown dimension",
            f"period: {period} if the question uses each item's approved period, otherwise the period asked for",
            "filters: other restrictions the question adds, as dimension = value, or none",
            "followup: none, replace, add, or keep; unclear if it cannot be determined",
            "advice_requested: yes or no",
            "ambiguous: none, or what is unclear, including uncertainty stated by the user",
            "unanswered: none, or the part of the question that cannot be answered",
            "rank_order: high_to_low or low_to_high for rank, otherwise none",
            "END_READING",
            f"Breakdown dimensions: {dimensions}.",
            "List every requested operation. For a follow-up, include an earlier item or metric only if the latest question adds to it or keeps it. Set ambiguous to none when the wording has one clear reading. Explain resolved readings before the block, not in it.",
        ]
    )
    if len(text) > INSTRUCTION_LIMIT:
        raise ValueError(f"Retrieval instruction is {len(text)} characters; the limit is {INSTRUCTION_LIMIT}.")
    return text
