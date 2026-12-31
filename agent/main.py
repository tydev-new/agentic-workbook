"""Bedrock AgentCore entrypoint for AgenticWorkbook.

The HTTP handler returns the deterministic shell in local mode.
EXECUTION_MODE=context runs the V1 AWS Context path: retrieve, then the
Policy Checker. AGENT_LOOP=1 is a V2 preview and stays off by default.
Handbook rules HB-1.1 through HB-4.4 live in
``context/handbook/merchandising_ops_handbook.md``.
"""

from __future__ import annotations

import os
from pathlib import Path

from agent.answerability import log_decision, run_agent_loop
from agent.report_catalog import planner_policy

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


def agent_loop_enabled() -> bool:
    return os.environ.get("AGENT_LOOP", "").strip() == "1"


def handle_request(payload, interpreter=None, world=None):
    """HTTP request logic. Tests pass a mock interpreter and never call AWS."""
    body = payload if isinstance(payload, dict) else {}
    prompt = str(body.get("prompt") or body.get("input") or "")
    if agent_loop_enabled():
        result = run_agent_loop(prompt, body, interpreter, world)
        log_decision(prompt, result)
        return result
    from agent.v1_engine import handle_v1_request, v1_enabled

    if v1_enabled():
        return handle_v1_request(body)
    return run_governed(prompt, body)


def planner_max_tokens() -> int:
    """Output budget for the planner. Haiku reasons before structured output, so 256 truncates."""
    raw = os.environ.get("PLANNER_MAX_TOKENS", "2048").strip()
    try:
        tokens = int(raw)
    except ValueError:
        tokens = 2048
    if tokens < 1:
        tokens = 2048
    return tokens


OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


def model_provider() -> str:
    """bedrock (default) or openrouter. Selected with MODEL_PROVIDER."""
    return os.environ.get("MODEL_PROVIDER", "bedrock").strip().lower() or "bedrock"


def build_model(max_tokens=None):
    """Build the planner or agent model for the selected provider.

    Bedrock stays the default. MODEL_PROVIDER=openrouter uses the OpenAI compatible
    client with OPENROUTER_API_KEY. The key is read from the environment and never logged.
    """
    model_id = os.environ.get("MODEL_ID", "").strip()
    if model_provider() == "openrouter":
        from strands.models.openai import OpenAIModel

        if not model_id:
            raise RuntimeError("MODEL_ID is required when MODEL_PROVIDER is openrouter")
        key = os.environ.get("OPENROUTER_API_KEY", "").strip()
        if not key:
            raise RuntimeError("OPENROUTER_API_KEY is not set")
        params = {"max_tokens": max_tokens} if max_tokens else {}
        return OpenAIModel(
            client_args={"api_key": key, "base_url": OPENROUTER_BASE_URL},
            model_id=model_id,
            params=params,
        )
    from strands.models import BedrockModel

    from agent.bedrock_client import planner_max_tokens

    chosen = model_id or DEFAULT_MODEL_ID
    kwargs = {"model_id": chosen, "max_tokens": planner_max_tokens(max_tokens)}
    return BedrockModel(**kwargs)


def build_runtime():
    """Construct the AgentCore app, the Bedrock model, and the Strands agent.

    Imported lazily so unit tests can exercise the shell without AWS packages.
    """
    from bedrock_agentcore.runtime import BedrockAgentCoreApp
    from pydantic import BaseModel, Field, field_validator
    from strands import Agent, tool
    from strands.models import BedrockModel

    class ReportProposal(BaseModel):
        metric: str | None = None
        period_kind: str | None = None
        promo_id: str | None = None
        report_id: str | None = None

    class ToolPlan(BaseModel):
        tools: list[str] = []

    class Explanation(BaseModel):
        text: str = ""

    class PlanStep(BaseModel):
        metric: str | None = None
        promo_id: str | None = None
        period_kind: str | None = None
        scope: str | None = None

    class CompositePlan(BaseModel):
        steps: list[PlanStep] = []
        combine: str | None = None
        dimension: str | None = Field(
            default=None,
            description="Breakdown axis. Allowed values are region and none. The promotion is the subject and is not a dimension.",
        )

        @field_validator("dimension", mode="before")
        @classmethod
        def _dimension(cls, value):
            from agent.interpret import normalize_dimension

            if value is None:
                return None
            return normalize_dimension(value)

    schemas = {"proposal": ReportProposal, "tools": ToolPlan, "explain": Explanation, "plan": CompositePlan}

    def complete(kind, prompt_text):
        # Fresh planner per call, no conversation state, no data tools, no write tool.
        planner = Agent(
            model=build_model(max_tokens=planner_max_tokens()),
            system_prompt=planner_policy(),
            callback_handler=None,
        )
        result = planner(
            prompt_text,
            structured_output_model=schemas[kind],
            limits={"turns": 3, "structured_output_attempts": 1},
        )
        output = getattr(result, "structured_output", None)
        if output is None:
            raise RuntimeError("model returned no structured proposal")
        return output.model_dump()

    from agent.interpret import StrandsInterpreter
    from agent.model_router import RoutedInterpreter

    if os.environ.get("USE_CONVERSE", "1").strip() != "0":
        loop_interpreter = RoutedInterpreter()
    else:
        loop_interpreter = StrandsInterpreter(complete)
    handbook = load_handbook()

    @tool
    def governed_workbook(prompt: str) -> str:
        """Build governed sheet writes for a merchandising question.

        Numbers, formulas, chart specs, and lineage come from the deterministic shell.
        """
        import json

        return json.dumps(run_governed(prompt))

    model = build_model()
    agent = Agent(
        model=model,
        tools=[governed_workbook],
        system_prompt=SYSTEM_PROMPT + "\n\nHandbook:\n" + handbook,
    )
    app = BedrockAgentCoreApp()

    @app.entrypoint
    def invoke(payload, context=None):
        # `agent` stays constructed for the shell tool. The flagged path uses
        # loop_interpreter and does not let that tool choose a number.
        _ = agent
        body = dict(payload) if isinstance(payload, dict) else {}
        session = ""
        if context is not None:
            session = str(getattr(context, "session_id", "") or "")
        if session:
            body["runtime_session_id"] = session
        return handle_request(body, loop_interpreter)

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
