"""Bedrock global on-demand rates used to estimate run cost.

Rates are USD per million tokens. Cached tokens are billed at the cache-read
rate when a model publishes one, otherwise at the input rate.
"""

from __future__ import annotations

# Global cross-region list prices. Haiku 5.5 and Sonnet 5 match the AWS
# Bedrock price list. Luna, Ergo, and Grok use the catalog rates named for
# this workbook.
RATES: dict[str, dict[str, float]] = {
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50, "cached": 0.01},
    "claude-sonnet-5": {"input": 2.00, "output": 10.00, "cached": 0.20},
    "gpt-6-luna": {"input": 0.10, "output": 0.50, "cached": 0.01},
    "ergo-1.0": {"input": 1.00, "output": 3.00, "cached": 1.00},
    "grok-4.7": {"input": 2.00, "output": 6.00, "cached": 2.00},
}

ALIASES: dict[str, str] = {
    "us.anthropic.claude-haiku-5-5": "claude-haiku-5-5",
    "global.anthropic.claude-haiku-5-5": "claude-haiku-5-5",
    "anthropic.claude-haiku-5-5": "claude-haiku-5-5",
    "us.anthropic.claude-sonnet-5": "claude-sonnet-5",
    "global.anthropic.claude-sonnet-5": "claude-sonnet-5",
    "anthropic.claude-sonnet-5": "claude-sonnet-5",
    "global.openai.gpt-6-luna": "gpt-6-luna",
    "openai.gpt-6-luna": "gpt-6-luna",
    "global.amazon.ergo-1.0": "ergo-1.0",
    "amazon.ergo-1.0": "ergo-1.0",
    "global.xai.grok-4.7": "grok-4.7",
    "xai.grok-4.7": "grok-4.7",
    "none": "none",
}


def canonical_model(model_id: str | None) -> str:
    raw = (model_id or "none").strip() or "none"
    if raw in ALIASES:
        return ALIASES[raw]
    lowered = raw.lower()
    for alias, name in ALIASES.items():
        if alias in lowered or name in lowered:
            return name
    return raw


def rates_for(model_id: str | None) -> dict[str, float]:
    name = canonical_model(model_id)
    if name == "none":
        return {"input": 0.0, "output": 0.0, "cached": 0.0}
    return dict(RATES.get(name) or {"input": 0.0, "output": 0.0, "cached": 0.0})


def estimate_usd(
    model_id: str | None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cached_tokens: int = 0,
) -> float:
    """Estimate USD from token counts. Unknown models cost 0 rather than a guess."""
    rates = rates_for(model_id)
    billed_input = max(int(input_tokens) - int(cached_tokens), 0)
    cost = (
        billed_input * rates["input"]
        + int(output_tokens) * rates["output"]
        + int(cached_tokens) * rates["cached"]
    ) / 1_000_000
    return round(cost, 8)
