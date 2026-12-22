"""Deterministic incoming-edge router.

The router picks the lightest valid path. Official answers still go through
the Policy Check Script. The model never publishes a number.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from agent.catalog import PROMOS_BY_ID
from agent.composite import derive_plan
from agent.interpret import detect_metric, normalize
from agent.report_catalog import exact_promos, load_report, mentioned_promos

_NEGATION = re.compile(
    r"\b(?:rather than|other than|excluding|except|without|not)\b"
)
_QUARTER = re.compile(r"\b(?:q[1-4]|quarter)\b")
_BREAKDOWN = re.compile(
    r"\b(?:by|per|each|across|for\s+each|in\s+each)\s+(?:the\s+|all\s+|our\s+)?regions?\b"
    r"|\bregion(?:al)?\s+(?:breakdown|breakout|split|view)\b"
    r"|\b(?:breakdown|breakout|split)\s+by\s+regions?\b"
    r"|\bby store\b|\bper store\b|\beach store\b|\bstore level\b"
)
_COMPOSITE = re.compile(r"\b(?:compare|versus|vs|difference|ratio|rank|why)\b")
_EXPLICIT_METRIC = re.compile(
    r"\b(?:sales[_\s-]?lift|promo(?:tion)?[_\s-]?lift|gross[_\s-]?margin(?:[_\s-]?percent)?"
    r"|margin dollars|margin percent|lift)\b"
)
_CASUAL = re.compile(
    r"\b(?:how did|how was|perform(?:ed|ance)?|do(?:ne)?|look|show|what about)\b"
)


@dataclass(frozen=True)
class PathDecision:
    path: str
    reason: str
    metric: str | None = None
    promo_id: str | None = None
    period_kind: str = "promo_window"


def route_path(prompt: str, history: list | None = None) -> PathDecision:
    """Send the question down plain_code, single_model, or full_loop."""
    text = normalize(prompt)
    prior = normalize(
        " ".join(
            str(turn.get("content") or "")
            for turn in (history or [])
            if isinstance(turn, dict) and turn.get("role") == "user"
        )
    )
    blob = normalize(text + " " + prior)
    if not text:
        return PathDecision("single_model", "empty_or_short")
    if _needs_full_loop(text, blob):
        return PathDecision("full_loop", "composite_or_lookup")
    if _plain_code_ready(text, prior):
        named = exact_promos(text) or exact_promos(prior)
        metric = _explicit_metric(text) or _explicit_metric(prior)
        promo_id = named[0].promo_id if len(named) == 1 else None
        return PathDecision("plain_code", "unambiguous_official", metric, promo_id)
    return PathDecision("single_model", "needs_nl_parse")


def _needs_full_loop(text: str, blob: str) -> bool:
    derived = derive_plan(text) or derive_plan(blob)
    if derived is not None:
        return True
    if _COMPOSITE.search(text) or _BREAKDOWN.search(text):
        return True
    named, status, _typed = mentioned_promos(text)
    if status == "ambiguous" or len(named) >= 2:
        return True
    return False


def _plain_code_ready(text: str, prior: str) -> bool:
    if _NEGATION.search(text) or _QUARTER.search(text):
        return False
    if _CASUAL.search(text) and not _explicit_metric(text):
        return False
    named = exact_promos(text)
    if len(named) != 1:
        if prior and len(exact_promos(text)) == 0 and len(exact_promos(prior)) == 1:
            named = exact_promos(prior)
        else:
            return False
    if len(named) != 1:
        return False
    metric = _explicit_metric(text) or (_explicit_metric(prior) if prior else None)
    spec = load_report()
    if metric not in spec["metrics"]:
        return False
    if len(_named_metrics(text) or _named_metrics(prior)) > 1:
        return False
    # A named period must be the promo window or the handbook baseline.
    if _QUARTER.search(text):
        return False
    if re.search(r"\b(?:week before|prior week|week prior|prior 7 days)\b", text):
        return False
    promo = PROMOS_BY_ID[named[0].promo_id]
    prior_days = re.search(r"\bprior\s+(\d+)\s+days\b", text)
    if prior_days and int(prior_days.group(1)) != promo.length_days:
        return False
    return True


def _named_metrics(text: str) -> set[str]:
    found: set[str] = set()
    blob = text or ""
    if re.search(r"\blift\b", blob):
        found.add("sales_lift")
    if "margin" in blob and re.search(r"\bpercent\b|percent of sales|as a percent", blob):
        found.add("gross_margin_percent")
    elif "margin" in blob:
        found.add("gross_margin")
    return found


def _explicit_metric(text: str) -> str | None:
    named = _named_metrics(text)
    if len(named) == 1:
        return next(iter(named))
    if not text or not _EXPLICIT_METRIC.search(text):
        # "sales lift" is explicit. Bare "lift" is also an approved alias.
        if re.search(r"\blift\b", text or ""):
            return "sales_lift"
        return None
    return detect_metric(text)


def code_proposal(decision: PathDecision) -> dict:
    """Structured query plan built in Python for the plain_code path."""
    spec = load_report()
    promo_id = decision.promo_id
    metric = decision.metric
    report_id = spec["report_id"] if promo_id and metric in spec["metrics"] else None
    return {
        "metric": metric,
        "period": {"kind": decision.period_kind or "promo_window"},
        "scope": {"promo_id": promo_id},
        "report_id": report_id,
    }


def required_tools(metric: str | None) -> list[str]:
    spec = load_report()
    return list((spec["metrics"].get(metric or "") or {}).get("required_tools") or [])


class CodeInterpreter:
    """Zero-LLM interpreter. Code writes the plan and names the required lookups."""

    def __init__(self, proposal: dict, plan: dict | None = None):
        self._proposal = dict(proposal)
        self._plan = plan
        self.propose_calls = 0
        self.tool_calls = 0

    def propose(self, prompt: str, history: list | None = None) -> dict:
        del prompt, history
        self.propose_calls += 1
        return dict(self._proposal)

    def next_tool(self, proposal: dict, used: list[str]):
        self.tool_calls += 1
        metric = proposal.get("metric") or self._proposal.get("metric")
        for name in required_tools(metric if isinstance(metric, str) else None):
            if name not in used:
                return name
        return None

    def explain(self, decision: dict) -> str:
        del decision
        return ""

    def plan(self, prompt: str, history: list | None = None) -> dict:
        del history
        if self._plan is not None:
            return dict(self._plan)
        derived = derive_plan(normalize(prompt))
        if derived is None:
            return {"unparsed": True}
        return derived


class SingleModelInterpreter:
    """One structured proposal call. Lookups are chosen in code, not by a tool loop."""

    def __init__(self, inner):
        self.inner = inner
        self.propose_calls = 0

    def propose(self, prompt: str, history: list | None = None) -> dict:
        self.propose_calls += 1
        if self.inner is None:
            return {"unparsed": True}
        return self.inner.propose(prompt, history)

    def next_tool(self, proposal: dict, used: list[str]):
        metric = proposal.get("metric")
        for name in required_tools(metric if isinstance(metric, str) else None):
            if name not in used:
                return name
        return None

    def explain(self, decision: dict) -> str:
        del decision
        return ""

    def plan(self, prompt: str, history: list | None = None) -> dict:
        if self.inner is None or not hasattr(self.inner, "plan"):
            return {"unparsed": True}
        return self.inner.plan(prompt, history)
