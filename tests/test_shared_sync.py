"""Verify canonical shared V1/V2 modules match context/shared/shared_manifest.json."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "context" / "shared" / "shared_manifest.json"
LOCATIONS = {
    "reading_contract.py": ROOT / "agent" / "reading_contract.py",
    "rulebook.py": ROOT / "agent" / "rulebook.py",
    "sql_guard.py": ROOT / "agent" / "sql_guard.py",
    "access_policy.json": ROOT / "context" / "shared" / "access_policy.json",
    "breakdown_policy.json": ROOT / "context" / "shared" / "breakdown_policy.json",
}


def test_shared_files_match_manifest():
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    expected = data["files"]
    assert set(expected.keys()) == set(LOCATIONS.keys())
    for name, path in LOCATIONS.items():
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        assert actual == expected[name], f"Shared file drift in {name}: {actual} != {expected[name]}"
