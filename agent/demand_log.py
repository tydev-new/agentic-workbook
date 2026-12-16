"""Local demand log for metrics the rulebook does not approve yet.

The file is JSON lines. It needs no AWS. Writing a line never edits the
report spec. The assumed definition is a proposal for the rulebook owner.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_PATH = Path("build") / "demand-log.jsonl"


def log_path() -> Path:
    raw = os.environ.get("DEMAND_LOG_PATH", "").strip()
    return Path(raw) if raw else DEFAULT_PATH


def record_demand(
    *,
    question: str,
    assumed_definition: str,
    role: str,
    metric_key: str,
    outcome: str,
    rulebook_version: str,
) -> dict:
    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    prior = _read(path)
    count = 1 + sum(1 for row in prior if row.get("metric_key") == metric_key)
    entry = {
        "question": " ".join((question or "").split())[:500],
        "assumed_definition": assumed_definition,
        "role": role,
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "rulebook_version": rulebook_version,
        "metric_key": metric_key,
        "outcome": outcome,
        "count": count,
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=True) + "\n")
    return entry


def read_demand() -> list[dict]:
    return _read(log_path())


def most_asked(limit: int = 10) -> list[dict]:
    rows = _read(log_path())
    counts = Counter(row.get("metric_key") or "unknown" for row in rows)
    latest: dict[str, dict] = {}
    for row in rows:
        latest[row.get("metric_key") or "unknown"] = row
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    result = []
    for key, count in ordered[:limit]:
        row = latest.get(key) or {}
        result.append(
            {
                "metric_key": key,
                "count": count,
                "assumed_definition": row.get("assumed_definition") or "",
                "rulebook_version": row.get("rulebook_version") or "",
                "role": row.get("role") or "",
            }
        )
    return result


def _read(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows
