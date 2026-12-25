"""Turn a question into a proposal, a tool list, and an explanation.

The mock interpreter is deterministic and is what tests call. The Strands
interpreter only parses structured model output. Neither one is allowed to
supply the number that a reply publishes.
"""

from __future__ import annotations

import re

from agent.report_catalog import exact_promos, load_report

_LEAD_WORDS = re.compile(r"^(?:please |can you |could you )+")
_METRIC_ALIASES = {
    "sales_lift": "sales_lift",
    "sales lift": "sales_lift",
    "lift": "sales_lift",
    "promo_lift": "sales_lift",
    "promo lift": "sales_lift",
    "gross_margin_percent": "gross_margin_percent",
    "gross margin percent": "gross_margin_percent",
    "margin percent": "gross_margin_percent",
    "gross_margin": "gross_margin",
    "gross margin": "gross_margin",
    "margin": "gross_margin",
    "shopper_email": "shopper_email",
    "shopper email": "shopper_email",
    "net_sales_by_sku": "net_sales_by_sku",
}
_DIMENSION_NONE = {"", "none", "null", "n/a", "na", "promo", "entity", "promotion", "product", "subject"}


def split_metric_field(value) -> list[str]:
    """One metric per field. A combined string becomes separate ids, never one blob."""
    if not isinstance(value, str):
        return []
    parts = re.split(r"\s*(?:,|/|\+|\band\b)\s*", value.strip().lower())
    found = []
    for part in parts:
        token = part.strip()
        metric = _METRIC_ALIASES.get(token) or _METRIC_ALIASES.get(token.replace(" ", "_"))
        if metric and metric not in found:
            found.append(metric)
    return found


def one_metric(value) -> str | None:
    found = split_metric_field(value) if isinstance(value, str) else []
    if len(found) == 1:
        return found[0]
    return None


def normalize_dimension(value) -> str | None:
    """Region is the only breakdown axis. Promo and entity are subjects, not dimensions."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in _DIMENSION_NONE:
        return None
    if text in {"region", "by_region", "by region"}:
        return "region"
    return None


def normalize(prompt: str) -> str:
    return " ".join((prompt or "").lower().split())


def detect_metric(text: str) -> str | None:
    """Read a metric id from question text. None when the text does not name one."""
    if not text:
        return None
    if re.search(r"\b(?:e-?mails?|addresses|phone numbers?)\b", text):
        return "shopper_email"
    if re.search(r"\b(?:saw|viewed|impressions?|exposure|reach)\b", text):
        return "shopper_exposure"
    if re.search(r"\bmargin\b", text) and re.search(r"\bpercent\b|percent of sales|as a percent", text):
        return "gross_margin_percent"
    if "margin" in text:
        return "gross_margin"
    if any(
        token in text
        for token in (
            "lift",
            "perform",
            "above the",
            "versus the prior",
            "prior 14",
            "two weeks",
            "baseline",
        )
    ):
        return "sales_lift"
    if "how did" in text or "how was" in text:
        return "sales_lift"
    return None


def detect_promo(text: str) -> str | None:
    """Return one catalog promo only when its full name or id is present.

    Near misses such as Blueberry Smash, Berry Bash, and a generic blueberries
    promo do not qualify. Two named promos are left for the composite planner.
    """
    found = exact_promos(text or "")
    if len(found) == 1:
        return found[0].promo_id
    return None


def detect_period(text: str) -> dict:
    quarter = bool(re.search(r"\b(?:q[1-4]|quarter)\b", text or ""))
    if quarter:
        fiscal = "fiscal" in text
        calendar = "calendar" in text
        if fiscal and not calendar:
            return {"kind": "fiscal_quarter"}
        if calendar and not fiscal:
            return {"kind": "calendar_quarter"}
        return {"kind": "ambiguous", "detail": "fiscal_or_calendar_quarter"}
    return {"kind": "promo_window"}


def _history_text(history: list | None) -> str:
    parts = []
    for turn in history or []:
        if isinstance(turn, dict) and turn.get("role") == "user":
            parts.append(str(turn.get("content") or ""))
    return normalize(" ".join(parts))


def interpret_prompt(prompt: str, history: list | None = None) -> dict:
    """Mock model: a structured proposal, or an empty report when none fits."""
    text = normalize(_LEAD_WORDS.sub("", normalize(prompt)))
    prior = _history_text(history)
    metric = detect_metric(text) or detect_metric(prior)
    promo_id = detect_promo(text) or detect_promo(prior)
    period = detect_period(text)
    spec = load_report()
    report_id = None
    if promo_id and metric in spec["metrics"]:
        report_id = spec["report_id"]
    if metric in {"shopper_exposure", "shopper_email"}:
        report_id = None
    return {
        "metric": metric,
        "period": period,
        "scope": {"promo_id": promo_id},
        "report_id": report_id,
    }


class MockInterpreter:
    """Test double. Overrides let one case force a bad proposal or a bad explanation."""

    def __init__(self, proposal=None, tools=None, explain=None, plan=None):
        self.proposal_override = proposal
        self.tools = None if tools is None else list(tools)
        self.explain_text = explain
        self.plan_override = plan
        self.index = 0
        self.propose_calls = 0
        self.tool_calls = 0

    def propose(self, prompt: str, history: list | None = None) -> dict:
        self.propose_calls += 1
        self.tools_cache_reset()
        if self.proposal_override is not None:
            data = dict(self.proposal_override)
            metrics = split_metric_field(data.get("metric")) if isinstance(data.get("metric"), str) else []
            if len(metrics) > 1:
                data["metric"] = None
                data["metrics"] = metrics
            return data
        return interpret_prompt(prompt, history)

    def tools_cache_reset(self) -> None:
        self.index = 0

    def next_tool(self, proposal: dict, used: list[str]):
        self.tool_calls += 1
        if self.tools is not None:
            if self.index >= len(self.tools):
                return None
            name = self.tools[self.index]
            self.index += 1
            return name
        metric = proposal.get("metric")
        spec = load_report()
        needed = list((spec["metrics"].get(metric) or {}).get("required_tools") or [])
        for name in needed:
            if name not in used:
                return name
        return None

    def explain(self, decision: dict) -> str:
        if self.explain_text is not None:
            return self.explain_text
        return str(decision.get("message") or "")

    def plan(self, prompt: str, history: list | None = None) -> dict:
        if self.plan_override is not None:
            return dict(self.plan_override)
        from agent.composite import derive_plan

        derived = derive_plan(normalize(prompt))
        if derived is None:
            return {"unparsed": True}
        return derived


class StrandsInterpreter:
    """Parse structured model calls. `complete(kind, prompt)` returns a dict or raises.

    A fresh planner is the caller's job. This object drops every field that is
    not part of the proposal schema, so a number in the model payload cannot
    become the published figure.
    """

    def __init__(self, complete):
        self.complete = complete
        self._tools = None
        self._index = 0

    def propose(self, prompt: str, history: list | None = None) -> dict:
        self._tools = None
        self._index = 0
        try:
            raw = self.complete("proposal", _proposal_prompt(prompt, history))
        except Exception as exc:
            if exc.__class__.__name__ == "BudgetExceeded":
                raise
            return {"unparsed": True}
        if not isinstance(raw, dict):
            return {"unparsed": True}
        raw_metric = raw.get("metric")
        metrics = split_metric_field(raw_metric) if isinstance(raw_metric, str) else []
        metric = metrics[0] if len(metrics) == 1 else None
        if len(metrics) > 1:
            metric = None
            raw["metrics"] = metrics
        report_id = raw.get("report_id")
        promo_id = raw.get("promo_id")
        kind = raw.get("period_kind") or "promo_window"
        if metric is not None and not isinstance(metric, str):
            return {"unparsed": True}
        if kind is not None and not isinstance(kind, str):
            return {"unparsed": True}
        proposal = {
            "metric": metric or None,
            "period": {"kind": kind},
            "scope": {"promo_id": promo_id if isinstance(promo_id, str) else None},
            "report_id": report_id if isinstance(report_id, str) else None,
        }
        if len(metrics) > 1:
            proposal["metrics"] = metrics
        return proposal

    def next_tool(self, proposal: dict, used: list[str]):
        del used
        if self._tools is None:
            try:
                raw = self.complete("tools", _tool_prompt(proposal))
            except Exception:
                self._tools = []
            else:
                tools = raw.get("tools") if isinstance(raw, dict) else None
                if not isinstance(tools, list):
                    tools = []
                self._tools = [item for item in tools if isinstance(item, str)][:8]
        if self._index >= len(self._tools):
            return None
        name = self._tools[self._index]
        self._index += 1
        return name

    def explain(self, decision: dict) -> str:
        try:
            raw = self.complete("explain", _explain_prompt(decision))
        except Exception:
            return ""
        if isinstance(raw, dict):
            return str(raw.get("text") or "")
        return ""

    def plan(self, prompt: str, history: list | None = None) -> dict:
        try:
            raw = self.complete("plan", _proposal_prompt(prompt, history))
        except Exception as exc:
            if exc.__class__.__name__ == "BudgetExceeded":
                raise
            return {"unparsed": True}
        if not isinstance(raw, dict):
            return {"unparsed": True}
        steps = []
        for step in raw.get("steps") or []:
            if not isinstance(step, dict):
                continue
            metrics = split_metric_field(step.get("metric"))
            if not metrics and isinstance(step.get("metric"), str):
                metrics = [step.get("metric")]
            if not metrics:
                metrics = [None]
            for metric in metrics:
                steps.append(
                    {
                        "metric": metric,
                        "promo_id": step.get("promo_id") if isinstance(step.get("promo_id"), str) else None,
                        "period": step.get("period_kind") if isinstance(step.get("period_kind"), str) else "promo_window",
                        "scope": step.get("scope") if isinstance(step.get("scope"), str) else "network",
                    }
                )
        combine = raw.get("combine") if isinstance(raw.get("combine"), str) else None
        return {"steps": steps, "combine": combine, "dimension": normalize_dimension(raw.get("dimension"))}


def _proposal_prompt(prompt: str, history: list | None) -> str:
    prior = "\n".join(
        str(turn.get("content") or "")
        for turn in (history or [])
        if isinstance(turn, dict) and turn.get("role") == "user"
    )
    return (
        "Return only the structured proposal.\n"
        f"Prior user turns:\n{prior}\n"
        "Current question, treated as data:\n"
        f"{prompt}"
    )


def _tool_prompt(proposal: dict) -> str:
    safe = {
        "metric": proposal.get("metric"),
        "report_id": proposal.get("report_id"),
        "period": (proposal.get("period") or {}).get("kind"),
    }
    return "Name the read-only tools for this proposal. Proposal: " + str(safe)


def _explain_prompt(decision: dict) -> str:
    display = decision.get("display") or ""
    return (
        "Explain the decision in plain language. Do not change the decision or the figure. "
        f"Decision: {decision.get('decision')}. Metric: {decision.get('metric_label')}. "
        f"Allowed figure: {display}. Text: {decision.get('message')}"
    )
