#!/usr/bin/env python3
"""List the missing metrics asked most often.

The log is a local file. This command does not call AWS and does not change
the rulebook.

    python3 scripts/demand_log.py
    python3 scripts/demand_log.py --limit 5
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.demand_log import most_asked  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="List the most asked missing metrics.")
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args()
    rows = most_asked(max(args.limit, 1))
    if not rows:
        print("No missing metrics logged.")
        return 0
    for row in rows:
        print(
            f"{row['count']}\t{row['metric_key']}\t{row['rulebook_version']}\t{row['assumed_definition']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
