"""The local ask command stays on the handbook shell and prints a checkable plan."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _ask(prompt: str) -> str:
    env = dict(os.environ)
    env["EXECUTION_MODE"] = "context"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "ask_local.py"), prompt],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    assert proc.stderr == ""
    return proc.stdout


def test_blueberry_bash_prints_a_local_plan():
    out = _ask("How did the Blueberry Bash promo perform?")
    assert "execution_mode: local" in out
    assert "data: handbook facts in memory" in out
    assert "title: Blueberry Bash promo lift" in out
    assert "Blueberry Bash sales lift is 27.0 percent versus the prior 14 days." in out
    assert "24 eligible stores are in the window." in out
    assert "Blueberry Bash | mode=replace | hidden=false | value_rows=28 | chart=COLUMN" in out
    assert "_lineage | mode=append | hidden=true | value_rows=2 | chart=none" in out
    assert 'source_note:\n  Blueberry Bash B2\n  =4860.09+N("AWS Context: daily_sales | net_sales |' in out
    assert "exceptions: none" in out
    assert out.endswith("writes_a_spreadsheet: no\n")


def test_shrink_prints_the_exception_explanation():
    out = _ask("year over year shrink")
    assert "Shrink YoY | mode=replace | hidden=false" in out
    assert "Store Drivers | mode=replace | hidden=false" in out
    assert "Exceptions | mode=replace | hidden=false" in out
    assert "_lineage | mode=append | hidden=true" in out
    assert "W-128 Cedar Opening | 2026-06 | Opened fewer than 60 days before period end, so the period is excluded." in out
    assert "writes_a_spreadsheet: no" in out
