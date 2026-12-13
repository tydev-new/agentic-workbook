"""Bedrock AgentCore entrypoint for AgenticWorkbook.

The HTTP handler returns the deterministic shell. Strands and Bedrock are
wired for narration and for tool using sessions, and they are not allowed
to invent a governed number. Handbook rules HB-1.1 through HB-4.4 live in
``context/handbook/merchandising_ops_handbook.md``.
"""

from __future__ import annotations

import os
from pathlib import Path

from agent.catalog import (
    AS_OF_UTC,
    LINEAGE_COLUMNS,
    PROMOS,
    SKUS,
    STORES,
    W128_ID,
    W128_OPENED,
)
from agent.metrics import (
    exclusion_cutoff,
    raw_month_metric,
    raw_promo_net_sales,
    store_age_days,
    store_is_eligible,
)
from agent.routing import route_intent, select_promo
from agent.sheets import (
    _sourced,
    build_lineage,
    build_monthly_trend,
    build_promo_performance,
    build_shrink_yoy,
    build_top_skus,
    run_governed,
)

DEFAULT_MODEL_ID = "us.anthropic.claude-haiku-5-5"

SYSTEM_PROMPT = """You are AgenticWorkbook, a governed produce analytics assistant.
When the user asks for a workbook result, call the governed_workbook tool.
Never invent sales, margin, shrink, lift, or store eligibility.
HB-2.1 excludes a store that opened fewer than 60 days before the period end.
HB-2.2 compares promo and non promo windows on observed totals only.
Explain the tool result in plain language. Do not change its numbers, formulas, or lineage.
"""


def handbook_path() -> Path:
    env = os.environ.get("HANDBOOK_PATH", "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[1] / "context" / "handbook" / "merchandising_ops_handbook.md"


def load_handbook() -> str:
    path = handbook_path()
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8")


def build_runtime():
    """Construct the AgentCore app, the Bedrock model, and the Strands agent.

    Imported lazily so unit tests can exercise the shell without AWS packages.
    """
    from bedrock_agentcore.runtime import BedrockAgentCoreApp
    from strands import Agent, tool
    from strands.models import BedrockModel

    handbook = load_handbook()

    @tool
    def governed_workbook(prompt: str) -> str:
        """Build governed sheet writes for a merchandising question.

        Numbers, formulas, chart specs, and lineage come from the deterministic shell.
        """
        import json

        return json.dumps(run_governed(prompt))

    model = BedrockModel(model_id=os.environ.get("MODEL_ID", DEFAULT_MODEL_ID))
    agent = Agent(
        model=model,
        tools=[governed_workbook],
        system_prompt=SYSTEM_PROMPT + "\n\nHandbook:\n" + handbook,
    )
    app = BedrockAgentCoreApp()

    @app.entrypoint
    def invoke(payload, context=None):
        body = payload if isinstance(payload, dict) else {}
        prompt = str(body.get("prompt") or body.get("input") or "")
        # The shell owns every number. The Strands agent remains available for narration.
        _ = agent
        _ = context
        return run_governed(prompt, body)

    return app, agent


def main() -> None:
    app, _agent = build_runtime()
    app.run()


if __name__ == "__main__":
    main()


__all__ = [
    "AS_OF_UTC",
    "DEFAULT_MODEL_ID",
    "LINEAGE_COLUMNS",
    "PROMOS",
    "SKUS",
    "STORES",
    "W128_ID",
    "W128_OPENED",
    "_sourced",
    "build_lineage",
    "build_monthly_trend",
    "build_promo_performance",
    "build_runtime",
    "build_shrink_yoy",
    "build_top_skus",
    "exclusion_cutoff",
    "raw_month_metric",
    "raw_promo_net_sales",
    "route_intent",
    "run_governed",
    "select_promo",
    "store_age_days",
    "store_is_eligible",
]
