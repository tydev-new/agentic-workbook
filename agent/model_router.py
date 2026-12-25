"""Configurable model router, escalation, and per-run budgets.

The default model is the fast cheap catalog entry. Escalation happens only
when state shows a harder plan, or when a first pass fails validation or
returns empty on a question code can already read.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from agent.bedrock_client import CATALOG, BedrockConverseClient, planner_max_tokens
from agent.interpret import StrandsInterpreter, normalize_dimension, split_metric_field
from agent.pricing import estimate_usd
from agent.report_catalog import load_report, planner_policy

DEFAULT_FAST_MODEL = "global.openai.gpt-6-luna"
DEFAULT_ESCALATION_MODEL = "global.anthropic.claude-sonnet-5"


def default_model_id() -> str:
    return (
        os.environ.get("DEFAULT_MODEL_ID", "").strip()
        or os.environ.get("MODEL_ID", "").strip()
        or DEFAULT_FAST_MODEL
    )


def escalation_model_id() -> str:
    return os.environ.get("ESCALATION_MODEL_ID", "").strip() or DEFAULT_ESCALATION_MODEL


def _int_env(name: str, fallback: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return fallback
    try:
        value = int(raw)
    except ValueError:
        return fallback
    return value if value > 0 else fallback


def _float_env(name: str, fallback: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return fallback
    try:
        value = float(raw)
    except ValueError:
        return fallback
    return value if value > 0 else fallback


@dataclass
class BudgetState:
    max_model_calls: int = 8
    max_tokens: int = 24000
    max_usd: float = 1.0
    model_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    estimated_usd: float = 0.0
    models_used: list[str] = field(default_factory=list)
    escalated: bool = False
    cap_hit: str | None = None

    @classmethod
    def from_env(cls) -> "BudgetState":
        return cls(
            max_model_calls=_int_env("MAX_MODEL_CALLS", 8),
            max_tokens=_int_env("MAX_RUN_TOKENS", 24000),
            max_usd=_float_env("MAX_RUN_USD", 1.0),
        )

    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens + self.cached_tokens

    def would_exceed(self) -> str | None:
        if self.model_calls >= self.max_model_calls:
            return "model_calls"
        if self.total_tokens() >= self.max_tokens:
            return "tokens"
        if self.estimated_usd >= self.max_usd:
            return "usd"
        return None

    def record(self, model_id: str, usage: dict[str, int]) -> None:
        self.model_calls += 1
        self.input_tokens += int(usage.get("input_tokens") or 0)
        self.output_tokens += int(usage.get("output_tokens") or 0)
        self.cached_tokens += int(usage.get("cached_tokens") or 0)
        self.estimated_usd = round(
            self.estimated_usd
            + estimate_usd(
                model_id,
                usage.get("input_tokens") or 0,
                usage.get("output_tokens") or 0,
                usage.get("cached_tokens") or 0,
            ),
            8,
        )
        if model_id not in self.models_used:
            self.models_used.append(model_id)


def budget_outcome(reason: str) -> dict:
    decision = "ASK" if reason == "model_calls" else "STOP"
    return {
        "decision": decision,
        "reason": "budget_exceeded",
        "metric": None,
        "metric_label": "budget",
        "message": (
            "The run stopped before another model call. A configured budget cap was reached. "
            "No preview was created."
        ),
        "evidence": [],
        "preview": None,
        "apply_enabled": False,
        "writes": [],
        "charts": [],
        "highlights": [],
        "loop": {"lookups": 0, "cap": 4, "tools": [], "refused": []},
        "model_explanation": None,
        "budget_cap": reason,
    }


def should_escalate(prompt: str, plan: dict | None = None, proposal: dict | None = None) -> bool:
    """True when state shows a harder plan or a failed first pass."""
    text = (prompt or "").lower()
    if any(token in text for token in (" not ", "excluding", "except", "without", "rather than", "other than")):
        if any(token in text for token in ("compare", "rank", "why", "region", "difference", "ratio")):
            return True
    if " by region" in text or "across region" in text or "why " in text:
        if plan and (plan.get("unparsed") or not plan.get("steps")):
            return True
    if isinstance(plan, dict):
        if plan.get("unparsed") or not (plan.get("steps") or []):
            return True
        if plan.get("combine") not in {None, "compare", "difference", "ratio", "rank", "breakdown"}:
            return True
    if isinstance(proposal, dict) and proposal.get("unparsed"):
        return True
    return False


class BudgetExceeded(Exception):
    def __init__(self, cap: str):
        super().__init__(cap)
        self.cap = cap


class RoutedInterpreter:
    """Live interpreter that calls Bedrock converse and tracks budget state."""

    def __init__(
        self,
        client: BedrockConverseClient | None = None,
        default_model: str | None = None,
        escalation_model: str | None = None,
        budget: BudgetState | None = None,
        trace=None,
    ):
        self.client = client or BedrockConverseClient()
        self.default_model = default_model or default_model_id()
        self.escalation_model = escalation_model or escalation_model_id()
        self._budget_template = budget or BudgetState.from_env()
        self.budget = self._budget_template
        self.trace = trace
        self.current_model = self.default_model
        self._tools = None
        self._index = 0
        self._system = planner_policy()

    def _fresh_budget(self) -> BudgetState:
        template = self._budget_template
        return BudgetState(
            max_model_calls=template.max_model_calls,
            max_tokens=template.max_tokens,
            max_usd=template.max_usd,
        )

    def begin_request(self, trace=None) -> None:
        """Clear per-request counters so a long-lived interpreter is safe to reuse."""
        self.budget = self._fresh_budget()
        self.current_model = self.default_model
        self._tools = None
        self._index = 0
        self.trace = trace

    def _guard(self) -> None:
        cap = self.budget.would_exceed()
        if cap:
            self.budget.cap_hit = cap
            raise BudgetExceeded(cap)

    def _call(self, kind: str, prompt: str) -> dict:
        self._guard()
        spec = load_report()
        schema_hint = {
            "proposal": (
                "Return JSON with keys metric, period_kind, promo_id, report_id. "
                f"report_id must be exactly {spec['report_id']!r} when the question maps to that report. "
                "Allowed metric values: sales_lift, gross_margin, gross_margin_percent. "
                "Allowed period_kind values: promo_window, fiscal_quarter, calendar_quarter, ambiguous. "
                "promo_id must be a catalog id such as PR-2602. Use null when the catalog cannot represent the question."
            ),
            "tools": "Return JSON with key tools, a list of read-only tool names.",
            "explain": "Return JSON with key text.",
            "plan": "Return JSON with keys steps, combine, dimension.",
        }[kind]
        payload_prompt = schema_hint + "\n" + prompt
        parsed, usage, _text = self.client.complete_json(
            self.current_model,
            payload_prompt,
            self._system,
            planner_max_tokens(),
        )
        self.budget.record(self.current_model, usage)
        if self.trace is not None:
            self.trace.add_usage(
                self.current_model,
                usage.get("input_tokens") or 0,
                usage.get("output_tokens") or 0,
                usage.get("cached_tokens") or 0,
            )
        if parsed is None:
            raise RuntimeError("model returned no structured proposal")
        return parsed

    def escalate(self) -> bool:
        if self.current_model == self.escalation_model:
            return False
        if self.escalation_model == self.default_model:
            return False
        self.current_model = self.escalation_model
        self.budget.escalated = True
        if self.trace is not None:
            self.trace.escalated = True
            self.trace.model_id = self.current_model
        return True

    def propose(self, prompt: str, history: list | None = None) -> dict:
        helper = StrandsInterpreter(lambda kind, text: self._call(kind, text))
        try:
            proposal = helper.propose(prompt, history)
        except BudgetExceeded:
            raise
        except Exception:
            proposal = {"unparsed": True}
        if proposal.get("unparsed"):
            # StrandsInterpreter swallows planner errors. Re-raise a budget stop.
            if self.budget.cap_hit:
                raise BudgetExceeded(self.budget.cap_hit)
        if should_escalate(prompt, proposal=proposal) and self.escalate():
            try:
                proposal = helper.propose(prompt, history)
            except BudgetExceeded:
                raise
            except Exception:
                proposal = {"unparsed": True}
            if proposal.get("unparsed") and self.budget.cap_hit:
                raise BudgetExceeded(self.budget.cap_hit)
        return proposal

    def next_tool(self, proposal: dict, used: list[str]):
        del used
        if self._tools is None:
            helper = StrandsInterpreter(lambda kind, text: self._call(kind, text))
            name = helper.next_tool(proposal, [])
            self._tools = list(helper._tools or [])
            self._index = 0
            if name is None and not self._tools:
                return None
        if self._index >= len(self._tools):
            return None
        name = self._tools[self._index]
        self._index += 1
        return name

    def explain(self, decision: dict) -> str:
        helper = StrandsInterpreter(lambda kind, text: self._call(kind, text))
        return helper.explain(decision)

    def plan(self, prompt: str, history: list | None = None) -> dict:
        helper = StrandsInterpreter(lambda kind, text: self._call(kind, text))
        try:
            plan = helper.plan(prompt, history)
        except BudgetExceeded:
            raise
        except Exception:
            plan = {"unparsed": True}
        if isinstance(plan, dict) and plan.get("unparsed") and self.budget.cap_hit:
            raise BudgetExceeded(self.budget.cap_hit)
        if should_escalate(prompt, plan=plan) and self.escalate():
            try:
                plan = helper.plan(prompt, history)
            except BudgetExceeded:
                raise
            except Exception:
                plan = {"unparsed": True}
            if isinstance(plan, dict) and plan.get("unparsed") and self.budget.cap_hit:
                raise BudgetExceeded(self.budget.cap_hit)
        if isinstance(plan, dict):
            plan["dimension"] = normalize_dimension(plan.get("dimension"))
            steps = []
            for step in plan.get("steps") or []:
                if not isinstance(step, dict):
                    continue
                metrics = split_metric_field(step.get("metric")) if isinstance(step.get("metric"), str) else []
                if metrics:
                    step = dict(step)
                    step["metric"] = metrics[0]
                steps.append(step)
            plan["steps"] = steps
        return plan


def supported_models() -> tuple[str, ...]:
    return CATALOG
