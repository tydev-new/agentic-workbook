"""Shared access rulebook adapter for V1.

Access comes only from the canonical access_policy.json and breakdown_policy.json
via agent.rulebook, and SQL/row checks use agent.sql_guard. Question text is not used.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from agent.rulebook import (
    AccessPolicy,
    load_access_policy as _load_rulebook,
    load_breakdown_classification,
    resolve_access_paths,
)
from agent.sql_guard import check_rows_access, check_sql_access

ROOT = Path(__file__).resolve().parents[1]
ACCESS_PATH = ROOT / "context" / "shared" / "access_policy.json"
BREAKDOWN_PATH = ROOT / "context" / "shared" / "breakdown_policy.json"

_CACHE: dict[tuple[str, str, str, str], AccessPolicy | None] = {}


def _effective_paths() -> tuple[Path, Path]:
    return resolve_access_paths(ACCESS_PATH, BREAKDOWN_PATH)


def _first_declared_dataset(access_path: Path) -> str:
    try:
        raw = json.loads(access_path.read_text(encoding="utf-8"))
        datasets = raw.get("datasets") or {}
        if isinstance(datasets, dict) and datasets:
            return next(iter(datasets.keys()))
    except Exception:
        pass
    return ""


def resolve_dataset(dataset: str | None = None, policy: dict[str, Any] | None = None) -> str:
    if dataset:
        return str(dataset).strip()
    env_ds = os.environ.get("ACCESS_DATASET", "").strip()
    if env_ds:
        return env_ds
    access_path, _ = _effective_paths()
    if isinstance(policy, dict):
        pid = str(policy.get("dataset_id") or "").strip()
        if pid:
            try:
                raw = json.loads(access_path.read_text(encoding="utf-8"))
                if pid in (raw.get("datasets") or {}):
                    return pid
            except Exception:
                pass
    return _first_declared_dataset(access_path)


def _breakdown_classification(breakdown_path: Path | None = None) -> str:
    _, default_bp = _effective_paths()
    return load_breakdown_classification(breakdown_path or default_bp)


def load_access_policy(
    dataset: str | None = None,
    access_path: Path | str | None = None,
    breakdown_path: Path | str | None = None,
) -> AccessPolicy | None:
    eff_ap, eff_bp = _effective_paths()
    ap = Path(access_path) if access_path is not None else eff_ap
    bp = Path(breakdown_path) if breakdown_path is not None else eff_bp
    ds = str(dataset).strip() if dataset else resolve_dataset(None)
    cls = _breakdown_classification(bp)
    key = (str(ap), str(bp), ds, cls)
    if key in _CACHE:
        return _CACHE[key]
    policy = _load_rulebook(ds, ap, bp, breakdown_classification=cls)
    _CACHE[key] = policy
    return policy


def access_role(role: str, dataset: str | None = None) -> dict[str, Any] | None:
    policy = load_access_policy(dataset=dataset)
    if policy is None:
        return None
    decl = (policy.roles or {}).get(str(role or "").strip().lower())
    return decl if isinstance(decl, dict) else None


def role_may_official_metric(role: str, metric_id: str, dataset: str | None = None) -> bool:
    policy = load_access_policy(dataset=dataset)
    decl = access_role(role, dataset=dataset)
    if policy is None or decl is None or not decl.get("official"):
        return False
    spec = (policy.metrics or {}).get(metric_id) or {}
    roles = {str(item).strip().lower() for item in spec.get("roles") or []}
    return str(role or "").strip().lower() in roles


def check_executed(sql: str, rows, role: str, official_result: bool, dataset: str | None = None) -> str:
    """Return a denial reason, or empty when the executed SQL and rows are allowed."""
    policy = load_access_policy(dataset=dataset)
    if policy is None:
        return "no access policy for this dataset"
    allowed, reason, _trace = check_sql_access(sql or "", role, policy, official_result)
    if not allowed:
        return reason or "denied"
    ok, row_reason = check_rows_access(list(rows or []), role, policy)
    if not ok:
        return row_reason or "denied"
    return ""


def dimension_status(dimension: str, metric: str, dataset: str | None = None) -> str:
    policy = load_access_policy(dataset=dataset)
    if policy is None:
        return "unsupported"
    dim = policy.resolve_dimension_id(dimension)
    return policy.dimension_status(dim, metric)


def strip_unallowed_returned_columns(rows, role: str, dataset: str | None = None):
    """Drop returned measure columns this role cannot read when they were not authorized."""
    policy = load_access_policy(dataset=dataset)
    decl = access_role(role, dataset=dataset)
    if policy is None or decl is None:
        return []
    allowed_qualified = {str(item).lower() for item in decl.get("exploratoryColumns") or []}
    allowed = {item.split(".")[-1] for item in allowed_qualified}
    for dname in decl.get("exploratoryDerived") or []:
        dkey = str(dname)
        allowed.add(dkey.lower())
        dspec = (policy.derived or {}).get(dkey) or {}
        for col in dspec.get("outputColumns") or []:
            allowed.add(str(col).lower())

    measure_names = {
        col.lower()
        for cols in (policy.schema or {}).values()
        for col, kind in cols.items()
        if str(kind).lower() == "measure"
    }
    for dname, dspec in (policy.derived or {}).items():
        measure_names.add(str(dname).lower())
        for col in (dspec or {}).get("outputColumns") or []:
            measure_names.add(str(col).lower())
    for mid, mspec in (policy.metrics or {}).items():
        measure_names.add(str(mid).lower())
        for col in (mspec or {}).get("outputColumns") or []:
            measure_names.add(str(col).lower())
        src_cols = {str(c).lower() for c in ((mspec or {}).get("sourceColumns") or [])}
        if src_cols and src_cols <= allowed_qualified:
            allowed.add(str(mid).lower())
            for col in (mspec or {}).get("outputColumns") or []:
                allowed.add(str(col).lower())

    cleaned = []
    for row in rows or []:
        if not isinstance(row, dict):
            cleaned.append(row)
            continue
        kept = {}
        for key, value in row.items():
            name = str(key).lower()
            if name in measure_names and name not in allowed:
                continue
            kept[key] = value
        cleaned.append(kept)
    return cleaned
