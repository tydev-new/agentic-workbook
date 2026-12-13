"""Shared paths and environment checks for the setup scripts."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, "").strip()
    if value:
        return value
    if default is not None:
        return default
    raise SystemExit(f"Set {name}.")


def real_env(name: str) -> str:
    """Reject empty values and angle bracket placeholders."""
    value = env(name)
    if "<" in value or ">" in value:
        raise SystemExit(f"{name} is still a placeholder. Set a real value before calling AWS.")
    return value


def region() -> str:
    return env("AWS_REGION", "us-east-1")


def account_id() -> str:
    return real_env("AWS_ACCOUNT_ID")


def demo_bucket() -> str:
    return real_env("DEMO_BUCKET")
