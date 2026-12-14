"""Ask the local governed shell one question.

No AWS account and no model call. This script sets EXECUTION_MODE=local,
so a sourced .env cannot send the question to AWS. The answer uses the same
handbook facts as scripts/generate_dataset.py. It does not read the Parquet files.
"""

from __future__ import annotations

import argparse
import os

os.environ["EXECUTION_MODE"] = "local"

from common import ROOT  # noqa: F401
from agent.sheets import run_governed


def _col_name(index: int) -> str:
    n = index + 1
    letters = ""
    while n:
        n, rem = divmod(n - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _source_note(writes: list) -> list[str]:
    for write in writes:
        for r, row in enumerate(write.get("values") or []):
            for c, cell in enumerate(row):
                if isinstance(cell, str) and cell.startswith("=") and '+N("' in cell:
                    ref = f"{write.get('sheet')} {_col_name(c)}{r + 1}"
                    return ["source_note:", f"  {ref}", f"  {cell}"]
    return ["source_note: none"]


def _chart(result: dict, sheet: str) -> str:
    kinds = [
        str(chart.get("type") or "")
        for chart in result.get("charts") or []
        if chart.get("sheet") == sheet and chart.get("type")
    ]
    if not kinds:
        return "none"
    return ",".join(kinds)


def _exceptions(writes: list) -> list[str]:
    for write in writes:
        if write.get("sheet") != "Exceptions":
            continue
        values = list(write.get("values") or [])
        if len(values) < 2:
            return ["exceptions: 0"]
        header = list(values[0])

        def cell(row: list, name: str) -> str:
            if name not in header:
                return ""
            return str(row[header.index(name)])

        lines = [f"exceptions: {len(values) - 1}"]
        for row in values[1:]:
            who = f"{cell(row, 'Store')} {cell(row, 'Store Name')}".strip()
            lines.append(f"  {who} | {cell(row, 'Period')} | {cell(row, 'Detail')}")
        return lines
    return ["exceptions: none"]


def report(prompt: str) -> str:
    os.environ["EXECUTION_MODE"] = "local"
    result = run_governed(prompt)
    lines = [
        "execution_mode: local",
        "data: handbook facts in memory",
        f"prompt: {prompt}",
        f"intent: {result.get('intent', '')}",
        f"title: {result.get('title', '')}",
        "highlights:",
    ]
    for item in result.get("highlights") or []:
        lines.append(f"  {item}")
    lines.append("sheets:")
    for write in result.get("writes") or []:
        name = write.get("sheet", "")
        values = write.get("values") or []
        hidden = "true" if write.get("hidden") else "false"
        lines.append(
            f"  {name} | mode={write.get('mode', '')} | hidden={hidden}"
            f" | value_rows={len(values)} | chart={_chart(result, name)}"
        )
    lines.extend(_source_note(result.get("writes") or []))
    lines.extend(_exceptions(result.get("writes") or []))
    lines.append("writes_a_spreadsheet: no")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Ask the local governed shell one question.")
    parser.add_argument(
        "prompt",
        nargs="?",
        default="How did the Blueberry Bash promo perform?",
        help="Question for the local shell",
    )
    args = parser.parse_args()
    print(report(args.prompt), end="")


if __name__ == "__main__":
    main()
