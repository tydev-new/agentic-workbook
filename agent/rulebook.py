"""Shared rulebook loader and AccessPolicy model for V1 and V2.

Reads access_policy.json and breakdown_policy.json for a declared dataset.
Contains zero dataset-specific names or formulas.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


class AccessPolicy:
    """Declarations from access_policy.json for one dataset, plus the breakdown setting."""

    def __init__(self, decl: dict[str, Any], breakdown_classification: str = "exploratory") -> None:
        self.decl = decl
        self.breakdown_classification = (
            breakdown_classification if breakdown_classification in ("exploratory", "official") else "exploratory"
        )
        self.dataset_meta: dict[str, Any] = dict(decl.get("datasetMeta") or {})
        self.schema: dict[str, dict[str, str]] = {
            t.lower(): {c.lower(): str(kind).lower() for c, kind in cols.items()}
            for t, cols in (decl.get("tables") or {}).items()
        }
        self.roles: dict[str, dict[str, Any]] = decl.get("roles") or {}
        self.derived: dict[str, dict[str, Any]] = decl.get("derivedMeasures") or {}
        self.metrics: dict[str, dict[str, Any]] = decl.get("officialMetrics") or {}
        self.dimensions: dict[str, dict[str, Any]] = decl.get("breakdownDimensions") or {}
        self.setting: dict[str, Any] = decl.get("breakdownSetting") or {}

    def kind(self, col: str) -> str:
        t, c = col.split(".", 1)
        return (self.schema.get(t) or {}).get(c, "unknown")

    def dimension_status(self, dim_id: str, metric: str) -> str:
        d = self.dimensions.get(dim_id) or {}
        status = "none"
        if metric in (d.get("officialFor") or []):
            status = "official"
        elif metric in (d.get("exploratoryFor") or []):
            status = "exploratory"
        elif metric in (d.get("unsupportedFor") or []):
            status = "unsupported"
        if (
            status == "exploratory"
            and self.breakdown_classification == "official"
            and dim_id in (self.setting.get("dimensions") or [])
            and metric in (self.setting.get("metrics") or [])
        ):
            status = "official"
        return status

    def metric_rounding(self, metric_id: str) -> dict[str, Any] | None:
        spec = self.metrics.get(metric_id) or {}
        cfg = spec.get("breakdownRounding")
        return cfg if isinstance(cfg, dict) else None

    def dimension_local_id(self, dim_id: str) -> str:
        spec = self.dimensions.get(dim_id) or {}
        alias = str(spec.get("localAlias") or "").strip()
        return alias or dim_id

    def resolve_dimension_id(self, name: str) -> str:
        target = str(name or "").strip()
        if target in self.dimensions:
            return target
        for dim_id, spec in self.dimensions.items():
            if str((spec or {}).get("localAlias") or "").strip() == target:
                return dim_id
        return target

    def dimension_column_map(self) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for dim_id, spec in self.dimensions.items():
            local_id = self.dimension_local_id(dim_id)
            cols = {dim_id.lower(), local_id.lower()}
            for col in (spec or {}).get("columns") or []:
                cols.add(str(col).split(".")[-1].lower())
            for col in (spec or {}).get("extraColumns") or []:
                cols.add(str(col).lower())
            out[local_id] = cols
        return out

    def preferred_table_for_column(self, column: str) -> str:
        col_l = str(column or "").strip().lower()
        for spec in self.dimensions.values():
            pref = str((spec or {}).get("preferredTable") or "").strip().lower()
            if not pref:
                continue
            dim_cols = {str(c).split(".")[-1].lower() for c in ((spec or {}).get("columns") or [])}
            if col_l in dim_cols:
                return pref
        return ""

    def entity_table(self) -> str | None:
        val = self.dataset_meta.get("entityTable")
        return str(val).strip() if val else None

    def entity_id_column(self) -> str | None:
        val = self.dataset_meta.get("entityIdColumn")
        return str(val).strip() if val else None

    def entity_name_column(self) -> str | None:
        val = self.dataset_meta.get("entityNameColumn")
        return str(val).strip() if val else None

    def catalog_date_column(self) -> str | None:
        val = self.dataset_meta.get("catalogDateColumn")
        return str(val).strip() if val else None

    def fact_table(self) -> str | None:
        val = self.dataset_meta.get("factTable")
        return str(val).strip() if val else None

    def fact_date_column(self) -> str | None:
        val = self.dataset_meta.get("factDateColumn")
        return str(val).strip() if val else None

    def item_id_pattern(self) -> str | None:
        val = self.dataset_meta.get("itemIdPattern")
        return str(val).strip() if val else None


def load_breakdown_classification(
    breakdown_path: Path | str | None,
    override: str | None = None,
    policy_fallback: str | None = None,
) -> str:
    if override in ("exploratory", "official"):
        return override
    value = None
    if breakdown_path:
        p = Path(breakdown_path)
        if p.exists():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                value = raw.get("breakdownClassification")
            except Exception:
                value = None
    if value not in ("exploratory", "official"):
        value = policy_fallback
    if value not in ("exploratory", "official"):
        value = "exploratory"
    return value


def resolve_access_paths(
    default_access_path: Path,
    default_breakdown_path: Path,
) -> tuple[Path, Path]:
    ap = os.environ.get("ACCESS_POLICY_PATH", "").strip()
    bp = os.environ.get("BREAKDOWN_POLICY_PATH", "").strip()
    return (Path(ap) if ap else default_access_path, Path(bp) if bp else default_breakdown_path)


def load_access_policy(
    dataset: str,
    access_path: Path | str,
    breakdown_path: Path | str | None = None,
    breakdown_classification: str | None = None,
) -> AccessPolicy | None:
    p = Path(access_path)
    if not p.exists():
        return None
    raw = json.loads(p.read_text(encoding="utf-8"))
    decl = (raw.get("datasets") or {}).get(dataset)
    if not isinstance(decl, dict):
        return None
    cls = load_breakdown_classification(breakdown_path, override=breakdown_classification)
    return AccessPolicy(decl, cls)


def load_access_policy_for_tables(
    used_tables: set[str] | list[str],
    access_path: Path | str,
    breakdown_path: Path | str | None = None,
    breakdown_classification: str | None = None,
    dataset: str | None = None,
) -> AccessPolicy | None:
    if dataset:
        return load_access_policy(dataset, access_path, breakdown_path, breakdown_classification)
    p = Path(access_path)
    if not p.exists():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    used = {str(t).lower() for t in (used_tables or []) if t}
    cls = load_breakdown_classification(breakdown_path, override=breakdown_classification)
    for _name, decl in (raw.get("datasets") or {}).items():
        declared = {t.lower() for t in (decl.get("tables") or {})}
        if used and used <= declared:
            return AccessPolicy(decl, cls)
    return None
