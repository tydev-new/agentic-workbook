"""Reuse an existing AWS Context ontology.

The context client can create, get, list, and delete an ontology. It cannot
update one. A given ontology id is reused only when it exists, is usable,
and still holds the policy metrics.
"""

from __future__ import annotations

USABLE_STATUSES = {"PUBLISHED", "DRAFT"}


def normalize_ontology(text: str) -> str:
    return "\n".join(line.strip() for line in (text or "").splitlines() if line.strip())


def ontology_problem(info: dict, ttl: str, policy: dict) -> str:
    status = str((info or {}).get("status") or "")
    if status not in USABLE_STATUSES:
        return f"Ontology status {status or 'unknown'} is not usable."
    source = str((info or {}).get("source") or "")
    if not source:
        return ""
    missing = [metric_id for metric_id in (policy.get("metrics") or {}) if metric_id not in source]
    if missing:
        return "Ontology is missing policy metrics: " + ", ".join(missing) + "."
    if normalize_ontology(source) != normalize_ontology(ttl):
        return "Ontology definitions differ from the policy. A new ontology is needed."
    return ""


def reuse_ontology(client, ontology_id: str, ttl: str, policy: dict, allow_mismatch: bool = False) -> str:
    info = client.get_ontology(ontologyId=ontology_id, sourceFormat="TURTLE")
    problem = ontology_problem(info, ttl, policy)
    if problem and not allow_mismatch:
        raise RuntimeError(problem)
    if problem and allow_mismatch:
        print("Warning: " + problem + " Continuing with the existing ontology because the override flag was set.")
    return str(info.get("id") or ontology_id)
